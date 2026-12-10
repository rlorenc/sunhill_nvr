# Sunhill NVR

**2.1.0-RC3 (kandydat laboratoryjny, NIE INSTALOWAĆ PRODUKCYJNIE):** walidacja źródła migracji jednym zapytaniem na tabelę, bez pomijania kontroli typów i długości. Retencja zdarzeń ogranicza teraz oba końce przedziału, pobiera klucze w kolejności indeksu `(camera_id,started_at,id)` i zachowuje uszkodzone odwrócone przedziały do diagnostyki. Test SQLite potwierdza ograniczony zakres indeksu i brak dodatkowego sortowania. Nowy `scripts/mariadb_scale_acceptance.py` generuje syntetyczne 3/10/50 GiB, przygotowuje zweryfikowaną migrację i mierzy niezależne zapisy oraz retencję na izolowanym InnoDB. W szybkim odbiorze obowiązkowy piąty test InnoDB na 16 MiB. Lokalnie rzeczywiście wygenerowano 3 226 710 016 B SQLite (3 497 984 metadane, 11 638 wpisów nagrań, 4 675 667 rekordów łącznie); walidacja 47 tabel i spójna kopia z SHA256 zaliczone. Retencja na tym zbiorze przed ostatnią optymalizacją usunęła oczekiwane 6600 metadanych i 2200 zdarzeń, zachowała HA oraz granice nagrań. Końcowa regresja 186 passed, 5 skipped, 30 subtests; 4 JS. Brak rzeczywistego odbioru MariaDB, powtórnego pełnego pomiaru 3 GiB po optymalizacji, testów 10/50 GiB i dwugodzinnej próby. Bez zmian API/HA, bez publikacji zdalnej i bez zmiany 80 statusów K/C/N. Zob. docs/mariadb-port.md.

**2.1.0-RC1 (kandydat laboratoryjny, NIE INSTALOWAĆ PRODUKCYJNIE):** kod migracji MariaDB, trwałe indeksowanie, kopie logiczne i offline cutover są przygotowane; brak odbioru InnoDB. Pełna instrukcja, ograniczenia i wyniki w [docs/mariadb-port.md](docs/mariadb-port.md). Poniższe wpisy o starszych wersjach są historyczne.

2.0.8: kompletność kopii oceniana per kamera (luki wewnętrzne do 3 s i łącznie do 1%, bez tolerancji brzegów i błędów transferu). Pełna diagnostyka gaps oraz coverage; bez zmian HA i schematu bazy. Kandydat instalacyjny: [HANDOVER](HANDOVER.md), [API](docs/backup-api.md).

2.0.7: czytelna struktura kopii alarmowych nowych incydentów, trwałe ścieżki, ochrona przed kolizjami i zachowanie deduplikacji. Aktualizacja z 2.0.6 bez zmian konfiguracji HA i istniejących plików zdalnych. Kandydat instalacyjny; odbiór i ograniczenia w [HANDOVER](HANDOVER.md), [API](docs/backup-api.md).

2.0.6: powrót do obsługi kamer sprzed tabletów. Przed aktualizacją usuń źródła Fully Kiosk z konfiguracji w 2.0.5 i zabezpiecz potrzebne nagrania. Szczegóły w [HANDOVER](HANDOVER.md).

2.0.2: kopie alarmowe FTP/FTPS/SFTP inicjowane przez HA z trwałą deduplikacją segmentów w obrębie incydentu, bez limitu przepustowości. [API kopii](docs/backup-api.md). Kandydat instalacyjny, bez odbioru produkcyjnego. Szczegóły: [CHANGELOG](CHANGELOG.md), [HANDOVER](HANDOVER.md).

**Niezależny rejestrator sieciowy IP do monitoringu wizyjnego.**

Sunhill NVR to samodzielnie hostowany system monitoringu dla Ubuntu Server, łączący podgląd na żywo, ciągłe nagrywanie, przeglądanie archiwum i zarządzanie kamerami w jednej aplikacji webowej. Dane, nagrania i konfiguracja pozostają na własnym serwerze, bez konieczności korzystania z chmury producenta kamer.

System jest używany w rzeczywistej instalacji monitoringu z 11 kamerami IP i wieloterabajtowym archiwum.

**2.0.2: kandydat do odbioru.** Analiza wyłącznie z natywnych danych kamer. Nie uzyskano jeszcze wyników CI Ubuntu 26.04 i odbioru fizycznych kamer. Nie wdrażać na produkcyjne archiwum przed weryfikacją na kopii instalacji.

## Najważniejsze funkcje

| Obszar | Możliwości |
| --- | --- |
| Podgląd na żywo | Wielokamerowa siatka, ręczna zmiana położenia i rozmiaru kafelków, powiększanie dwuklikiem i powrót do poprzedniego układu, pełny ekran, dźwięk i wybór jakości zapamiętywany dla każdej kamery. |
| Kamery IP | Dodawanie po adresie IP, wykrywanie strumieni RTSP przez ONVIF i znane ścieżki producentów, konfiguracja ręczna oraz identyfikacja modelu. |
| Sterowanie kamerami | Reflektor, IR, zoom optyczny, ostrość, autofocus, zapisane pozycje PTZ oraz wybrane ustawienia obrazu, dźwięku, detekcji i funkcji urządzenia. Wykrywanie dostępności per kamera Reolink. |
| Nagrywanie | Ciągłe nagrywanie RTSP do MP4 z zachowaniem oryginalnego strumienia wideo (HEVC z oznaczeniem `hvc1` po rozpoznaniu kodeka), segmenty RTSP od 30 sekund do 60 minut. |
| Archiwum | Oś czasu całej doby, kalendarz z podświetleniem wyłącznie dni zawierających nagrania wybranej kamery, przewijanie, zmienna prędkość, pełny ekran i odtwarzanie kilku kamer w tym samym czasie. Zoom cyfrowy i przesuwanie obrazu, wyszukiwanie zapisanych współrzędnych obiektów w wybranym obszarze (tylko jeśli kamera dostarcza metadane). W archiwum pojedynczej kamery automatyczny bezstratny remux starszych plików HEVC `hev1` na żądanie, jeżeli przeglądarka odrzuci źródło. |
| Zdarzenia AI | Alarmy z kamer Reolink (Baichuan lub CGI), filtrowanie, znaczniki i przejście do nagrania. Metadane ONVIF i natywne ramki Reolink BcMedia, ścieżki tylko z potwierdzonych identyfikatorów urządzenia. Brak lokalnego AI, OCR i generowania ramek. Możliwości potwierdzane per kamera; metadane wraz z dostępnymi nagraniami. |
| Import nagrań | Przyrostowe indeksowanie istniejących plików MP4, wybór kamery i okresu, wstrzymywanie skanu, liczniki postępu i bezpieczne czyszczenie starych pustych plików. |
| Eksport | Pobieranie oryginalnych plików, eksport wybranego fragmentu do MP4, zapisywanie klatek i ochrona pliku lub zakresu przed rotacją, lista chronionych nagrań i oznaczenie ich na osi czasu. |
| Magazyn danych | Konfigurowalne katalogi nagrań, bufora i eksportów, automatyczna rotacja, kontrola wolnego miejsca oraz wymiana dysku bez rejestrowania UUID. |
| Administracja | Konta użytkowników, uprawnienia do kamer, statystyki strumieni i nagrań, stan usług, diagnostyka; wewnętrzny audyt bez przeglądarki WWW. |
| Integracje | Zdarzenia i powiadomienia dla Home Assistant, dostęp lokalny i zdalny przez HTTPS oraz Cloudflare Tunnel. |

## Architektura

```text
Kamery IP
    | RTSP / ONVIF / Reolink CGI / Baichuan
    v
Sunhill NVR
    |-- go2rtc       - dystrybucja obrazu na żywo
    |-- FFmpeg       - nagrywanie, przetwarzanie i eksport
    |-- Python       - backend, API, indeksowanie i monitoring
    |-- SQLite       - konfiguracja, indeks nagrań i metadane zdarzeń
    |-- Nginx        - dostęp HTTP/HTTPS
    `-- systemd      - zarządzanie usługami
    |
    v
Przeglądarka WWW / opcjonalny Cloudflare Tunnel
```

Aplikacja nie wymaga osobnego klienta ani zewnętrznego serwera bazy danych. Nagrania są przechowywane jako pliki MP4, niezależnie od bazy SQLite. Wybór jakości podglądu nie zmienia jakości zapisu RTSP.

## Instalacja

Platforma: **Ubuntu Server 26.04 LTS**, serwer fizyczny lub maszyna wirtualna. Potrzebne są uprawnienia root, dostęp do sieci kamer, przestrzeń na nagrania i dostęp do repozytoriów zależności.

Rozpakuj wybraną wersję paczki, wejdź do jej katalogu i uruchom instalator jako root. Przykład na odizolowanej maszynie testowej dla kandydata 1.3.3:

```bash
tar -xzf sunhill-nvr-1.3.3.tar.gz
cd sunhill-nvr-1.3.3
bash install.sh
```

Bez argumentów instalator proponuje `nvr.local`, tworzy lokalny certyfikat TLS i katalogi pod `/opt/sunhill-nvr/media`. Po poprawnym uruchomieniu usług wypisuje `DONE`.

Opcjonalnie podaj nazwę hosta:

```bash
bash install.sh nvr.example.com
```

Dla osobnego, wcześniej zamontowanego dysku można podać drugi argument, np. `bash install.sh nvr.example.com /home/store`.

Instalator przygotowuje zależności, konfigurację usług i środowisko aplikacji. Pierwsze konto administratora utworzysz za pomocą kodu jednorazowego wyświetlonego podczas instalacji.

### Dostęp do aplikacji

- Sieć lokalna: `http://ADRES_IP_SERWERA` (prywatny IPv4).
- Domena: `https://nvr.example.com`.
- Cloudflare Tunnel dla domeny publicznej: origin `http://127.0.0.1:8080`.

HTTP po adresie IP jest przeznaczone wyłącznie dla zaufanej sieci lokalnej. Do dostępu zdalnego używaj HTTPS. Portów RTSP, audio i API kamer nie wystawiaj bezpośrednio do Internetu. Szczegóły konfiguracji: [magazyn i TLS](docs/storage-and-tls.md).

## Pierwsza konfiguracja

### Utworzenie pierwszego administratora przez WWW

1. Po zakończeniu instalacji skopiuj jednorazowy kod konfiguracji z terminala (ważny 24 godziny).
2. Otwórz adres aplikacji w przeglądarce w zaufanej sieci lokalnej lub przez HTTPS.
3. Rozwiń **Pierwsza konfiguracja** na ekranie logowania.
4. Wpisz kod, nazwę administratora, hasło i jego potwierdzenie. Minimalna długość hasła to 6 znaków; zalecane jest unikatowe hasło co najmniej 16 znaków.
5. Zatwierdź formularz, a następnie zaloguj się utworzonym kontem.

Jeżeli kod wygasł lub został zgubiony, wygeneruj nowy z konsoli jako root:

```bash
runuser -u sunhill -- env PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.cli renew-setup
```

Nowy kod zastępuje poprzedni. Nie udostępniaj go osobom postronnym.

### Alternatywnie: pierwszy administrator z konsoli

```bash
runuser -u sunhill -- env PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.cli complete-setup
```

Polecenie interaktywnie poprosi o nazwę administratora, hasło i potwierdzenie hasła (hasło nie jest wyświetlane). Po zakończeniu zaloguj się przez WWW. Oba polecenia konfiguracji początkowej działają wyłącznie wtedy, gdy w bazie nie ma jeszcze żadnego konta; nie resetują istniejącego administratora. Kolejne konta dodawaj w **Administracja / Użytkownicy**, wybierając rolę oraz uprawnienia.

### Konfiguracja kamer i nagrywania

1. W **Administracja / Kamery** dodaj kamerę, podając adres IP i dane logowania. Wybierz RTSP lub podgląd bez nagrywania. W razie potrzeby skonfiguruj adresy RTSP ręcznie.
2. W **Administracja / Nagrywanie** ustaw katalogi, długość segmentu RTSP i limity wolnej przestrzeni.
3. W **Administracja / Użytkownicy** skonfiguruj konta i dostęp do kamer.
4. W **Na żywo** wybierz jakość i układ podglądu; szybki włącznik LED znajduje się w menu kamery, jeżeli jest dostępny. Pozostałe ustawienia sprzętowe: **Administracja / Kamery / wybrana kamera / Ustawienia sprzętowe kamery**.

### Zdarzenia AI

W **Administracja / Kamery / wybrana kamera / Detekcja i zdarzenia AI** wybierz rejestrowane typy alarmów i retencję metadanych (domyślnie 365 dni). Domyślnie odbierane są alarmy osoby, pojazdu i zwierzęcia, jeżeli kamera udostępnia je przez Baichuan TCP 9000 lub CGI HTTP. Wykorzystywane są istniejące dane logowania RTSP do samodzielnej kamery. Stan połączenia jest widoczny w tym panelu. Nie zmieniamy stref ani ustawień AI urządzenia; detekcja nadal odbywa się na kamerze. CGI jest odpytywane co 3 s i może nie zarejestrować krótszych alarmów. Czas zdarzenia to czas odebrania alarmu przez NVR.

W **Zdarzenia** wybierz dzień, kamerę i typ. Odtwórz przechodzi do istniejącego segmentu; jeżeli segment nie został jeszcze zindeksowany lub został usunięty, aplikacja informuje o braku nagrania. Zdarzenia są również widoczne na osi archiwum. W 1.0.2 nie pobieramy jeszcze natywnych współrzędnych obiektu z dodatkowych metadanych strumienia Reolink. Nakładka w archiwum rysuje tylko rzeczywiście przekazane współrzędne, np. przez istniejący autoryzowany endpoint integracji zdarzeń (`box`: `[x,y,w,h]`, wartości znormalizowane do 0–1, opcjonalnie `zone`). Alarmy bez współrzędnych nie mają ramki. Nie zapisujemy miniatur, obrazów ani dodatkowych klipów zdarzeń.

W **Administracja / Stan systemu** sprawdzisz rozmiar jednej dotychczasowej bazy SQLite, WAL, liczbę nagrań i zdarzeń, wolne strony oraz uruchomisz ograniczoną czasowo kontrolę integralności i optymalizację statystyk (bez VACUUM). Retencja metadanych Reolink jest oddzielna od rotacji plików wideo; historyczne zdarzenia Home Assistant nie są przez nią usuwane. Aktualizacja rozszerza istniejący schemat, czysta instalacja inicjuje ten sam schemat automatycznie.

## Magazyn i import nagrań

Konfiguracja, baza i wydania aplikacji znajdują się pod `/opt/sunhill-nvr`. Katalogi mediów można wskazać niezależnie, np.:

```text
/home/store/kamery/
    .sunhill-staging/             # bufor nagrywania
    .sunhill-exports/             # gotowe eksporty
    cam-192-168-1-11/
        2026/11/25/
            132158.mp4
            20261125T132400+0100.mp4
```

Bufor musi znajdować się na tym samym systemie plików co nagrania. Eksporty mogą znajdować się na osobnym dysku. Ukryte podkatalogi bufora i eksportów nie są częścią archiwum kamer. Po wymianie dysku nie trzeba rejestrować jego tożsamości; należy zamontować go w skonfigurowanym miejscu i zapewnić dostęp użytkownikowi usługi `sunhill`.

Aby zaimportować istniejące pliki, umieść je w katalogach odpowiadających identyfikatorom kamer i dacie (`kamera/YYYY/MM/DD/HHMMSS.mp4`). W **Administracja / Nagrywanie / Indeksowanie archiwum** wybierz kamerę i opcjonalny zakres dat, a następnie uruchom indeksowanie. Nagrania pojawiają się w archiwum partiami, bez konieczności konwersji plików i bez zatrzymywania bieżącego zapisu RTSP.

Podczas indeksowania aplikacja automatycznie usuwa wyłącznie rozpoznane pliki MP4 o rozmiarze 0 B, starsze niż 24 godziny i niezmienione od co najmniej 5 minut, po ponownym sprawdzeniu aktywności, blokad, ochrony i tożsamości pliku. Nie usuwa niepustych uszkodzonych nagrań.

Od 1.4.3 podniesienie minimalnej rezerwy nie zatrzymuje zapisu RTSP. Rotacja rozpoczyna się przy wolnym miejscu poniżej minimum + połowa dodatkowego zapasu i dąży do minimum + pełny zapas. Awaryjne wstrzymanie zapisu następuje przy braku miejsca lub poniżej mniejszej z wartości: ustawione minimum i 10 GB. Podgląd rotacji nie utrzymuje wyłącznej blokady archiwum, a rzeczywiste usuwanie nadal chroni otwarte i oznaczone nagrania. Długotrwały eksport może odroczyć usuwanie; kontroluj faktyczne wolne miejsce.

## Aktualizacje

Rozpakuj nowszą paczkę i w jej katalogu wykonaj jako root:

```bash
bash install.sh --update
```

Aktualizator sprawdza manifest, wykonuje kopię konfiguracji i bazy danych, aktywuje nowe wydanie i kontroluje stan usług. Aktualizacje są inicjowane przez administratora; paczki należy pobierać z zaufanego źródła. Podczas aktualizacji występuje krótka przerwa w działaniu usług. Nie ma potrzeby ponownego dodawania kamer ani przenoszenia archiwum.

Tryby naprawcze i migracja mechanizmu recovery są opisane w [dokumentacji aktualizacji](docs/releasing.md). Nie są częścią zwykłej aktualizacji sprawnej instalacji.

## Dokumentacja

| Dokument | Zawartość |
| --- | --- |
| [Magazyn i TLS](docs/storage-and-tls.md) | Konfiguracja dysków, ścieżek i dostępu HTTPS |
| [Home Assistant](docs/home-assistant.md) | Zdarzenia, powiadomienia i przykładowe automatyzacje |
| [API kopii zewnętrznych](docs/backup-api.md) | Zlecenia HA, wysyłka FTP/FTPS/SFTP, kolejka i manifest |
| [Aktualizacje i recovery](docs/releasing.md) | Wydania, kopie, migracje i odzyskiwanie |
| [Analiza i odbiór 1.1.0](docs/analytics-1.1.0.md) | Dokument historyczny 1.1.x; lokalne modele wycofane w 1.2.0 |
| [Historia zmian](CHANGELOG.md) | Zmiany w kolejnych wersjach |
| [Specyfikacja](SPECIFICATION.md) | Uzgodnione wymagania funkcjonalne i techniczne |
| [Status techniczny](STATUS.md) | Wyniki testów i potwierdzenia wdrożeń |

## Rozwój projektu

Kod backendu znajduje się w `src/sunhill_nvr`, frontend w `src/sunhill_nvr/static`, a testy w `tests`.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
node tests/browser_smoke.js
```

Każda paczka zawiera manifest integralności i pełną historię Git (`sunhill-nvr-history.bundle`). Repozytorium można odtworzyć poleceniem:

```bash
git clone sunhill-nvr-history.bundle sunhill-nvr
```

Szczegóły przygotowania wydań i zasady pracy: [AGENTS.md](AGENTS.md) oraz [HANDOVER.md](HANDOVER.md).

### Ręczne przywracanie wersji (1.1.3+)

Od 2.0.3 zachowane punkty przywracania są dostępne wyłącznie w konsoli przez `bash install.sh --rollback-history`, `bash install.sh --rollback` i `bash install.sh --downgrade WERSJA`. Od 1.1.6 obowiązuje kontrakt RTSP-only, a pierwsza aktualizacja zgodnej instalacji z rozpakowanego wydania może wymagać przygotowania przypiętego recovery. Uwaga: przywracana jest historyczna baza, a nie migracja danych wstecz. [Instrukcja](docs/rollback-1.1.3.md).

### 1.1.4: diagnoza urządzeń i RTSP-only

Menu konta otwiera się kliknięciem nazwy użytkownika. Zawiera ustawienia i wylogowanie; zdarzenia pozostają na osi archiwum. Panel sprzętowy pokazuje potwierdzone funkcje; „Ponów diagnozę kamery” wymusza aktualny odczyt. Wynik zapisuje się w SQLite (24 h, wynik częściowy 120 s, zmiana konfiguracji unieważnia). Głos wymaga potwierdzonego kanału G.711; firmware wymaga deklaracji HTTPFirmwareUpgrade. Lokalna detekcja ruchu dodaje prostokąty z różnic kolejnych klatek (2 fps, do 32 kamer, bez rekonstrukcji starego archiwum). Limity i wydajność wymagają pomiarów na docelowym serwerze.

### 1.1.6: wyłącznie RTSP i widoczność ramek

Czysta instalacja: `bash install.sh`. Jedyny transport nagrywania to RTSP (opcja bez zapisu pozostaje); nie ma obsługi ani migracji FTP. Instalacje z niezgodnym manifestem lub trybem zapisu wymagają czystej instalacji. Aktualizacje i rollback zgodnych wersji pozostają. Nie usuwa się automatycznie danych i systemowych pakietów starszych instalacji. Historia Git i dokumentacja historyczna nie są przepisywane.

W Na żywo i Archiwum przycisk „Ukryj ramki AI” / „Pokaż ramki AI” steruje wyłącznie prostokątami, bez zmiany analityki i osi czasu. Ramki bez tekstu, w kolorze legendy. Preferencja zapisywana per konto. Wydanie testowe, CI Ubuntu nieodebrane.

### Pojemność HTTP (od 1.3.9)

Gunicorn API i media mają osobne pule. Przy 11 kamerach: 2 × 15 wątków API oraz 1 × 26 wątków media. Wliczane są wszystkie dodane kamery, także wyłączone. Domyślne limity na proces to 32 API i 64 media. Przy większym obciążeniu administrator może ustawić `SUNHILL_WEB_MAX_THREADS` w drop-in `sunhill-web.service` i `SUNHILL_MEDIA_MAX_THREADS` w `sunhill-media.service` (wartości 4–128); zmiana środowiska wymaga ponownego uruchomienia danej usługi. Zmiana liczby kamer jest rozpoznawana automatycznie przez kontroler i powoduje łagodny HUP tylko gdy zmienia się docelowa liczba wątków. Nagrywanie i go2rtc nie są restartowane przez mechanizm pojemności HTTP. Długie żądania HTTP mogą wymagać ponowienia podczas rotacji workerów. Port 8089 jest lokalny, musi być wolny.
