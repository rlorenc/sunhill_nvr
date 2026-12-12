# Sunhill NVR 3.0.17 - jeden audyt systemu

Kandydat na bazie 3.0.16 (`94f67b290997f51b7a10ffbdf31f452a110d511e`); SHA-256 paczki bazowej oraz 369 śledzonych plików zgodnych z HEAD. Wyłącznie nowa diagnostyka CLI, bez zmian zachowania usług, schematu 1 (48 tabel), rotacji, nagrywania, backupu, eksportu, konfiguracji MariaDB, max_connections, panelu i API. Nie ma puli połączeń ani dodatkowej usługi monitorującej. Nadal wymagany rzeczywisty odbiór MariaDB/Ubuntu.

## Uruchomienie na serwerze

Po odbiorze aktualizacji, jako root (dostęp do logów i katalogu MariaDB):

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/sunhill-nvr/current/app \
/usr/bin/python3 -m sunhill_nvr.system_audit --deep-db
```

Alternatywnie z rozpakowanej paczki `bash scripts/healthcheck.sh --deep-db`. Wrapper preferuje moduł z aktywnego wydania, a jeżeli nie istnieje, używa kodu z paczki. Można uruchomić na zgodnej instalacji 3.0.16 jeszcze przed aktualizacją, ale zostanie zgłoszona różnica wersji; wynik nie jest dowodem odbioru 3.0.17.

Zachowanie raportu (plik raportu jest jedynym zamierzonym zapisem przez operatora):

```bash
set -o pipefail
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/sunhill-nvr/current/app \
/usr/bin/python3 -m sunhill_nvr.system_audit --deep-db | tee /tmp/sunhill-health.txt
```

`--json` zwraca strukturalny raport wraz z kodem wyjścia. Domyślne okno logów 24 h, `--hours 72` zmienia na 3 doby. Limity per sekcja: 900 s, archiwum 3600 s. Można zwiększyć `--archive-timeout 7200` albo uruchomić tylko konkretną sekcję. Pełny odczyt archiwum i JSON historii AI może być obciążający na wieloterabajtowym magazynie. Proces obniża własny priorytet CPU (nice +10); można dodatkowo uruchomić pod `ionice -c2 -n7` w razie potrzeby. Nie uruchamiać jednocześnie kilku pełnych audytów. Nie trzeba zatrzymywać usług. Wyniki są obserwacjami w czasie działania, nie atomowym snapshotem.

## Sekcje

| Sekcja | Sprawdza |
|---|---|
| `host` | Wersję, manifest zainstalowanych plików, strukturę konfiguracji, CPU/RAM/swap, PSI CPU/memory/io, NTP |
| `services` | Systemd, stan i restarty jednostek, controller oneshot, go2rtc RTSP TCP, activity socket, HTTP web/media/nginx po loopback |
| `logs` | Journal usług i kernela, liczniki ostrzeżeń/błędów, RetentionBusy, błędy MariaDB, RTSP, PTS/DTS, rotacji, backupu/eksportu i I/O; bez publikowania treści wpisów |
| `database` | Połączenie read-only, rewizję i 48 tabel, silniki, kolumny, alokację danych/indeksów per tabela i sumarycznie, DATA_FREE per tabela, rzeczywiste zajęcie katalogu schematu i całego datadir (du -x), liczniki MariaDB, kontrolę spójności indeksu/ID/zdarzeń/backupów; opcjonalnie JSON historii AI |
| `storage` | Dostępność i tożsamość montowania archiwum, wolne miejsce archiwum/stagingu/eksportu/datadir/systemu, minimum i bufor z bazy |
| `cameras` | Liczbę, zakres i rozmiar nagrań w bazie per kamera, ostatni plik i tożsamość, stan recordera, staging, stream, zegar ONVIF, AI, ostatnie luki indeksu, pojedynczą klatkę RTSP i ostatni MP4 (próbka 256 pakietów PTS/DTS) |
| `queues` | Checkpoint i postęp indeksacji, zaległe hinty, stan/trend rotacji, intenty retencji, backupy, kolejki, wygasłe dzierżawy eksportu i rezerwacje, powiadomienia HA, chronione fizyczne pliki, pliki wynikowe ukończonych eksportów, zapisane stany health |
| `archive` | Pełną dwukierunkową kontrolę ścieżek i tożsamości z istniejącym `index_verify`, liczniki per kamera, próbki niezgodności, niestandardowe ścieżki MP4, puste katalogi, dowiązania i obce mounty |

Kody: `OK` potwierdzony wynik danej kontroli, `WARN` wymaga uwagi, `FAIL` stwierdzona awaria/niezgodność, `UNKNOWN` nie udało się potwierdzić, `SKIP` jawnie nieuruchomiona kontrola opcjonalna lub nieobowiązująca. Podsumowanie: 0 bez problemów w uruchomionych kontrolach, 1 ostrzeżenia/niepełna weryfikacja, 2 co najmniej jedna awaria. Raport nie jest certyfikatem kompletnego end-to-end NVR. Wskazówki z poleceniami dla problemów są tylko drukowane, nie wykonywane automatycznie.

Przykłady:

```bash
bash scripts/healthcheck.sh --quick
bash scripts/healthcheck.sh --only database --deep-db
bash scripts/healthcheck.sh --only archive --camera cam-192-168-1-14 --archive-timeout 7200
bash scripts/healthcheck.sh --only cameras --probe-streams
bash scripts/healthcheck.sh --only logs --hours 72
bash scripts/healthcheck.sh --only queues
```

`--quick` oznacza niepełną kontrolę: pomija pełne skanowanie, MP4, staging i raport luk; RTSP też jest pomijany, chyba że podano `--probe-streams`. `--no-probe-streams` wyłącza próby RTSP. `--deep-db` jest kosztownym pełnym sprawdzeniem składni JSON wybranych tabel historii AI, nie `CHECK TABLE` wszystkich stron InnoDB. Wykorzystanie `TABLE_ROWS`, `DATA_LENGTH`, `INDEX_LENGTH` to szacunki InnoDB. Nie sumować DATA_FREE, ponieważ może dotyczyć wspólnej przestrzeni tabel. `du -x` nie obejmuje zewnętrznych tablespace na innym systemie plików; rozmiar całego datadir zawiera również inne bazy i pliki serwera.

## Ograniczenia bezpieczeństwa i interpretacji

- Żadnego DELETE/UPDATE/INSERT, `OPTIMIZE TABLE`, restartu, naprawy plików, zmiany limitów, wysyłania powiadomień ani wykonywania testowego eksportu/backupów. Używa sesji `database.open_readonly`; HTTP GET po loopback to istniejące sondy zdrowia, RTSP odczytuje jedną klatkę. Nie loguje się do zdalnego backupu. Nie gwarantuje prawidłowości odtworzenia zdalnej kopii ani dostawy HA; sprawdza istniejące stany i rekordy lokalne.
- Limity czasu sekcji, do 10001 wpisów journal na jednostkę; ograniczony/brakujący journal nie jest dowodem braku błędów. Liczniki MariaDB są od ostatniego uruchomienia, ostrzeżenia mogą pochodzić ze starego incydentu lub planowanego restartu. Logi surowe należy zanonimizować przed udostępnieniem; raport nie czyta wartości tokenów/haseł/credentials.
- Pełny skan odczytuje pliki fizyczne i wiersze indeksu w obu kierunkach, nie odczytuje całej zawartości 11 TB nagrań i nie dekoduje każdego pliku. Pomija bardzo świeże pliki fizyczne (<30 s); rotacja może wywołać przejściowe różnice. Raport luk indeksu to nie dowód utraty nagrania. Pojedyncza klatka i próbka MP4 nie są pełnym testem strumienia ani całej historii. Nie wszystkie nieobsługiwane możliwości kamer stanowią awarię.
- Audyt jest niezależny od obowiązkowego runnera odbioru na izolowanej VM. Nie uruchamiać `scripts/mariadb_acceptance.py` na produkcji. Skrypt diagnostyczny jest przeznaczony właśnie do produkcji.

## Aktualizacja po pozytywnym odbiorze

```bash
sha256sum -c sunhill-nvr-3.0.17.sha256
tar -xzf sunhill-nvr-3.0.17.tar.gz
cd sunhill-nvr-3.0.17
bash install.sh --update
```

Bez reinstalacji i migracji schematu. Nie publikowano na GitHub.

## Wyniki lokalne

Końcowa regresja: **598 zaliczonych, 108 pominiętych, 194 podtesty zaliczone** (53,87 s), JavaScript 4/4; kompilacja Python i składnia Bash poprawne. Runner natywnego InnoDB zatrzymany na bramce systemctl (brak działającego systemd i serwera MariaDB). Nie zmieniono statusów 80 pozycji macierzy wymagań.

