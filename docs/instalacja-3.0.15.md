# Sunhill NVR 3.0.15 - współbieżna publikacja indeksu i backup zdarzeniowy

**Niezweryfikowany kandydat, nie wydanie produkcyjne.** Baza: 3.0.14, commit `9275e890ec9db500ca5c34ca22774bb1c07cfa0f`, suma SHA-256 zgodna, wszystkie 362 śledzone pliki paczki zgodne z HEAD. Zachowano rewizję schematu 1 (48 tabel), API, konfigurację, istniejące nagrania, ochronę, backup, HA i aktualizator. Nie wprowadzono panelu wydajności ani migracji DDL.

## 1. Synchronizacja publikacji indeksu

`archive.index_published_batch` korzysta ze współdzielonego wiersza domeny `archive` (`LOCK IN SHARE MODE`) i uporządkowanych wyłącznych blokad kamer w `system_settings` (`archive-publish-lock:<sha256(slug)>`). Wiersze są wewnętrznymi znacznikami blokad, nie ustawieniami UI. Dwa workery z rozłącznymi kamerami mogą wykonywać zapis równolegle. Dla tej samej kamery zmiany są serializowane. Pełne i historyczne uzgadnianie, ochrona i istniejące operacje wyłączne nadal korzystają z globalnego `FOR UPDATE`; blokada współdzielona nie jest awansowana do wyłącznej w tej samej transakcji. Zasady flock archiwum, stabilności indeksu, sprawdzania mount i fingerprintów nie zmieniły się. Przed zapisem ponownie odczytywana jest aktualna mapa ścieżek/ID. Nie wykonywać pracy dwóch wersji na jednym archiwum jednocześnie.

`DeferredIndex` rozdziela ograniczone okno trwałych hintów według kamery, a nie skrótu nazwy pliku. Każda kamera trafia do jednego workera w danym oknie; dwie niezależne sesje pozostają przypisane do wątków. Hints odczytane dla routingu są ponownie weryfikowane podczas replay. Nie usunięto stabilizacji potrzebnej retencji metadanych. Historyczne skany nadal mogą chwilowo blokować publikację SQL w ramach partii; niezależne transakcje dotyczą fast path i priorytetowej indeksacji rotatora korzystającej z `index_published_batch`, nie wszystkich zapisów bazy.

## 2. Identyfikatory i transakcje

Nowa alokacja w fast path: odczyt istniejących ścieżek, krótka osobna transakcja rezerwująca potrzebny zakres ID pod blokadą wiersza `archive_recording_sequence`, commit, a następnie osobna transakcja publikacji pod blokadami kamer. Uwzględnia `MAX(id)` i trwały highwater. Nie przechowuje rezerwacji jedynie w RAM. Przy niepewnym commicie rezerwacji nie wydaje ID; przy przerwanym zapisie nagrań zarezerwowane, nieużyte ID mogą pozostać pominięte. Nie wolno ich odzyskiwać ani resetować licznika. Jeżeli inny worker wcześniej opublikował ścieżkę, pozostaje jej dotychczasowe ID. Nieoczekiwana utrata wpisu prowadzi do odroczenia i ponownej weryfikacji, a nie do przydziału pod nieprawidłową kolejnością blokad.

Nowe rekordy fast path wstawiane są jednym parametryzowanym wielowierszowym INSERT do 64 rekordów, bez niejednoznacznego upsertu po dwóch unikatowych kluczach. Istniejące rekordy są aktualizowane po ID i ścieżce. Wstawienie tożsamości i informacji o audio pozostaje w tej samej transakcji. Natywne AUTO_INCREMENT nie zastępuje trwałego licznika nagrań: starszy aktualizator i odtwarzanie snapshotu oczekują highwater co najmniej MAX(id). Licznik pozostaje także dla historycznego indeksatora. Nie zmieniono alokatora identyfikatorów kamer.

Heartbeat eksportu przestał nabywać globalną blokadę `export`. Atomowy UPDATE sprawdza aktualny token, status, czas ważności i brak anulowania. Sam heartbeat nie zmienia statusu i nie przyjmuje nowego zadania. Claim, complete i cancel zachowują dotychczasowe blokady oraz sprawdzanie autoryzacji.

## 3. Zdarzeniowe zasilanie backupu

Po poprawnym zatwierdzeniu indeksu nowego nagrania i zwolnieniu blokady plików, `pending_index.replay_batch` przekazuje konkretne ścieżki do `backup_queue.publish_indexed`. Jedno zapytanie dla maksymalnie 64 ścieżek wyszukuje wyłącznie aktywne, nieprzeterminowane backupy z odpowiadającą kamerą i bez potwierdzonego pliku. Stosuje wspólny walidator czasu oraz pokrycia backupu; nie tworzy hintu dla niejednoznacznego lub niepasującego zakresu. Trwała kolejka zapisuje idempotentne klucze z datą i skrótem ścieżki. Dopiero po jej zapisie potwierdzany jest plik hintu `pending-index`. W razie restartu bazy marker pozostaje, nawet gdy wpis indeksu został już zatwierdzony. Następny replay weryfikuje tożsamość indeksu i ponawia zapis kolejki. Nie wznawia w ciemno transakcji o niepewnym wyniku. Nie przechowuje poświadczeń w kolejce. Włączenie alarmu po publikacji, brak hintu, import lub zmiana pliku są nadal uzgadniane przez istniejący backup worker. Kolejka nie jest ochroną lub autoryzacją usunięcia pliku.

Zachowano okresowe uzgadnianie (30 s) oraz pełne wyszukiwanie przed finalizacją. W 3.0.15 worker nadal może wykonać wcześniejsze uzgadnianie, gdy kolejka gotowych transferów jest pusta. Nie usunięto deduplikacji, zdalnej weryfikacji, manifestów ani ponownego używania sesji FTP/FTPS/SFTP z 3.0.14. Nie zmieniono retencji metadanych zakresowych z 3.0.14; weryfikacja nadal jest konserwatywna i może odroczyć sprzątanie przy braku kompletności lub upływie budżetu. Nie wdrożono równoległych incydentów, panelu i automatycznej zmiany schematu.

## 4. Wyniki i bramka odbioru

- Końcowa regresja `PYTHONPATH=src python -m pytest -q`: **582 zaliczone, 103 pominięte, 194 podtesty zaliczone, 0 błędów** (52,54 s). Testy celowane końcowej zmiany: 31 zaliczonych, 1 pominięty, 8 podtestów. JavaScript 4/4 (`browser_smoke`, `archive_watchdog`, `sync_seek`, `live_recovery`); kompilacja Python i składnia Bash poprawne. Macierz 80/80 zgodna, 75 K i 5 C; bez zmiany statusów odbioru.
- `test_backend_315.py`, `test_rotation_310.py`, `test_mariadb_runtime.py`: lokalna weryfikacja rezerwacji i błędu niepewnego commitu, grupowania kamer, zapisu kolejki po indeksie i przed ack, zwolnienia flock, granic czasu, atomowego heartbeat, blokady współdzielonej i resetu stanu transakcji. Nie jest to dowód rzeczywistej współbieżności InnoDB.
- `test_mariadb_backend_315.py`: trzy obowiązkowe scenariusze realnego InnoDB, w tym rozłączne kamery i konflikt tej samej kamery, konflikt wyłącznej blokady, niereużycie zakresu ID, ponowna publikacja, trwały backup hint oraz heartbeat niezależny od globalnej domeny. Wszystkie pozostają nieuruchomione. Runner odrzuca pominięte scenariusze.
- Próba `apt-get -o Acquire::Retries=0 -o Acquire::http::Timeout=4 update`: brak rozwiązywania `deb.debian.org` (trixie, updates i security). Brak binarnego serwera `mariadbd` i konektora Python `mariadb`. Środowisko Debian 13 nie ma działającego systemd. Próba uruchomienia `scripts/mariadb_acceptance.py --confirm-isolated-vm` zatrzymała się na kontroli `systemctl list-units` (exit 1), przed dostępem do bazy. Nie obchodzono bramki bezpieczeństwa. Ubuntu 26.04, prawdziwa MariaDB, SFTP i rzeczywiste kamery nie zostały odebrane.

### Odbiór na izolowanej VM Ubuntu 26.04

Nie wykonywać runnera na serwerze produkcyjnym. Na oddzielnej VM bez usług Sunhill, z lokalnym serwerem MariaDB i bez produkcyjnych danych:

```bash
sha256sum -c sunhill-nvr-3.0.15.sha256
tar -xzf sunhill-nvr-3.0.15.tar.gz
cd sunhill-nvr-3.0.15
sudo apt-get update
sudo apt-get install -y mariadb-server python3-mariadb-connector python3-cryptography python3-paramiko ffmpeg
sudo systemctl start mariadb
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner tworzy wyłącznie losowe schematy testowe i konto laboratoryjne. Wymaga wszystkich scenariuszy bez skipów; na błędzie zachowuje schematy do diagnozy. Potrzebne także istniejące zadania CI `verify`, `install-smoke`, `default-install`, `mariadb-runtime` dla dokładnego commitu. Na kopii archiwum wykonać test ciągłego nagrywania, odbudowy indeksu, rotacji, backupu i eksportu, w tym restart bazy podczas rezerwacji i podczas właściwego commitu. Potwierdzić brak utraty źródeł, stabilny trend wolnego miejsca, czas oczekiwania na blokady oraz brak rozrostu kolejki retencji. Nie uznawać samych testów lokalnych za zgodę na produkcję.

## 5. Aktualizacja po pozytywnym odbiorze

Ze zgodnej instalacji 3.x, bez reinstalacji i migracji DDL. Przed zmianą zachować kopię bazy i konfiguracji zgodnie z dotychczasową procedurą. Nie uruchamiać jednocześnie dwóch wersji. Nie usuwać wewnętrznych znaczników `archive-publish-lock:*`, `backup-queue:*`, `rotation-metadata:*` ani nie resetować highwater.

```bash
sha256sum -c sunhill-nvr-3.0.15.sha256
tar -xzf sunhill-nvr-3.0.15.tar.gz
cd sunhill-nvr-3.0.15
bash install.sh --update
```

Diagnostyka odczytowa po odbiorze:

```bash
mariadb sunhill_nvr -e "SELECT highwater,(SELECT COALESCE(MAX(id),0) FROM recordings) AS max_id FROM archive_recording_sequence WHERE id=1; SELECT COUNT(*) AS camera_lock_rows FROM system_settings WHERE \`key\` LIKE 'archive-publish-lock:%'; SELECT COUNT(*) AS backup_queue_entries FROM system_settings WHERE \`key\` LIKE 'backup-queue:%'; SELECT COUNT(*) AS metadata_pending FROM system_settings WHERE \`key\` LIKE 'rotation-metadata:%';"
```

Highwater musi być co najmniej max_id; różnica nie jest wyciekiem ani błędem. Liczba wpisów kolejki sama w sobie nie jest liczbą nieprzesłanych unikatowych plików (możliwe historyczne lub powtórne hinty). Dotychczasowy audyt SQL `scripts/database_audit.sql` i status rotacji pozostają dostępne. Nie zmieniono konfiguracji minimum i bufora. Optymalizacja globalnych blokad autoryzacji, backupu, pełnych skanów, pula połączeń DB i kolejne zmiany wymagają pomiarów oraz odbioru, a nie bezwarunkowego usuwania synchronizacji.
