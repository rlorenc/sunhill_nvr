# Oryginalne nagrania dla automatyzacji (1.4.7)

API jest dodatkiem do istniejącego API sesji. Użyj dedykowanego konta `viewer`
z prawem pobierania wyłącznie wymaganych kamer. Nie używaj konta administratora
ani tokenu do wprowadzania znaczników HA. API jest uwierzytelnione, ale nie jest
automatycznie ograniczone do LAN: obowiązuje istniejąca konfiguracja dostępu
HTTPS, Cloudflare i uprawnień. Dodatkowe ograniczenie sieciowe należy ustalić
w instalacji. Nie umieszczaj haseł w kodzie lub w parametrach URL.

1. `POST /api/login`, JSON `{"username":"...","password":"..."}`; zachowaj cookies sesji. Dla POST podaj nagłówek Origin odpowiadający adresowi NVR.
2. `GET /api/cameras` - identyfikatory dostępnych kamer (numeryczne `id`).
3. `GET /api/cameras/{id}/recordings-range?start=2026-12-03T13:20:00Z&end=2026-12-03T13:30:00Z` - przedział półotwarty [start,end), maksymalnie 24 godziny. Czas z offsetem lub UTC, nie lokalny bez offsetu. Plus w offsecie należy zakodować URL.
4. Pobierz `segments[].url` w tej samej sesji; są to istniejące endpointy `GET /api/recordings/{id}/file?download=1`, z obsługą HTTP Range, kontrolą uprawnień i tożsamości pliku oraz blokadą na czas odczytu. Nie ma ponownego kodowania, sklejania ani tworzenia kopii na dysku NVR.

Manifest zwraca `camera_id`, `start`, `end`, `segments` i `gaps`. Każdy segment ma
`id`, `start` (początek wybranego wycinka UTC), `duration` (sekundy wycinka),
`offset` (sekundy w oryginale), `file_start` (początek oryginału), `bytes` (rozmiar
całego oryginału), `url`. Nakładające się nagrania rozstrzyga istniejący planner
eksportu. Pliki z brzegów przedziału są pobierane w całości; dokładne cięcie
można wykonać na odbiorcy. `gaps` to brak pokrycia w indeksie. Brak nagrań
zwraca pustą listę i lukę obejmującą cały przedział. Nieznana strefa czasu lub
zbyt długi zakres: 400. Niejednoznaczny czas nagrania: 409. Brak sesji: 401,
brak prawa pobierania: 403. Manifest nie rezerwuje plików między żądaniami,
a zapis bieżącego segmentu nie jest jeszcze dostępny. Pobieranie może zwrócić
404, jeśli plik zniknął lub został podmieniony. Luki indeksowe nie są dowodem
fizycznej dostępności ani dekodowalności pliku.

Przykład na zewnętrznym komputerze z Pythonem i requests (hasło oraz adres w
zmiennych środowiskowych; katalog docelowy na innym urządzeniu lub storage):

```python
import os
from pathlib import Path
import requests

base = os.environ['NVR_URL'].rstrip('/')
if not base.startswith('https://'):
    raise ValueError('Wymagany HTTPS z zaufanym certyfikatem')
output = Path(os.environ['NVR_BACKUP_DIR'])
output.mkdir(parents=True, exist_ok=True)
with requests.Session() as session:
    login = session.post(base + '/api/login', headers={'Origin': base}, json={
        'username': os.environ['NVR_USER'], 'password': os.environ['NVR_PASSWORD'],
    }, timeout=15, allow_redirects=False)
    if login.status_code != 200:
        raise RuntimeError(f'Logowanie: HTTP {login.status_code}')
    inventory = session.get(base + '/api/cameras', timeout=15, allow_redirects=False)
    if inventory.status_code != 200:
        raise RuntimeError(f'Kamery: HTTP {inventory.status_code}')
    for camera in inventory.json()['cameras']:
        if not camera['enabled'] or not camera['may_download']:
            continue
        response = session.get(base + f"/api/cameras/{camera['id']}/recordings-range",
            params={'start': os.environ['NVR_START'], 'end': os.environ['NVR_END']},
            timeout=30, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f'Manifest: HTTP {response.status_code}')
        manifest = response.json()
        for item in manifest['segments']:
            dest = output / f"camera-{camera['id']}-{item['id']}.mp4"
            part = dest.with_suffix('.mp4.part')
            # Never follow an unexpected URL supplied in JSON.
            url = base + f"/api/recordings/{int(item['id'])}/file?download=1"
            with session.get(url, stream=True, timeout=(10, 60), allow_redirects=False) as media:
                if media.status_code != 200:
                    raise RuntimeError(f'Nagranie: HTTP {media.status_code}')
                with part.open('wb') as f:
                    for data in media.iter_content(256 * 1024):
                        f.write(data)
                if part.stat().st_size != item['bytes']:
                    raise RuntimeError('Niepełny plik')
            part.replace(dest)
        if manifest['gaps']:
            print('Luki indeksowe', camera['id'], manifest['gaps'])
```

To przykład klienta, nie gotowy system niezawodnej wysyłki. Produkcyjnie trzeba
utrwalić czas alarmu w kolejce poza NVR, powtarzać nieudane pobrania, zapisać
manifest wraz z kopiami, potwierdzić zapis na zewnętrznym celu, uwzględnić luki
oraz termin publikacji ostatniego segmentu. Nie pobierać wideo z wszystkich
kamer jednocześnie, jeśli ogranicza to zapis. Zakresy 24 h można dzielić na
krótsze. Do sprawdzenia ciągłości ostatnich 24 h użyć `gaps`, bez GET plików;
nie należy utożsamiać sumy luk z jedną ciągłą luką. Automatyczny alarm takiej
luki i zewnętrzny heartbeat nie zostały dodane do workera w 1.4.7.
