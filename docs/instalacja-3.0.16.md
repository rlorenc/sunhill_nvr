# Sunhill NVR 3.0.16 - współbieżna indeksacja i niezależne incydenty

**Niezweryfikowany kandydat.** Baza: 3.0.15 (`4d6d0b4eb0b0155e1e109ba0a66f4569d03404e0`), SHA-256 i zgodność wszystkich 365 śledzonych plików paczki z HEAD potwierdzone. Schemat MariaDB 1 (48 tabel), bez DDL, bez reinstalacji, z dotychczasową konfiguracją, nagraniami, backupami, HA, API i segmentami 900 s. Nie wprowadzono puli połączeń MariaDB ani zmian `max_connections`. Zachowana istniejąca pula sesji transportowych FTP/FTPS/SFTP; to nie jest pula połączeń DB. Brak panelu monitoringu i automatycznych napraw historycznych MP4.

## Indeksacja historyczna

- `index_control.py`: jednostki kamera/dzień, maksymalnie trzy różne kamery w jednej fali. Każdy worker posiada własne, zamykane połączenie. Jeden koordynator zapisuje trwały checkpoint po ukończeniu jednostki, aktualizuje `current_units`, `worker_count` i dotychczasowe liczniki. Zakończenie jednej kamery nie zależy od sukcesu pozostałych; następna fala rozpoczyna się po dołączeniu bieżących workerów. Nieukończone jednostki pozostają w planie, pauza/restart nie oznacza ich zakończenia. Chwilowe `RetentionBusy` odracza jednostkę, nie wykonuje ponownie niepewnej transakcji. Przy awarii DB zadanie wznawiane jest na nowym połączeniu. Skan recent zachowany; przy równoległej fali wykonywany między falami, bieżący Deferred Index nadal niezależny.
- `auxiliary_budget.py`: od 1 do 3 workerów historycznych, budżet przeliczany przy każdej fali według dostępnych CPU, load, MemAvailable i PSI I/O. Poniżej minimum miejsca (z panelu) lub przy dużym obciążeniu/niepełnej telemetrii jedna jednostka z jednym FFprobe. Przy dwóch/trzech równoległych jednostkach jeden FFprobe na jednostkę; pojedyncza jednostka na serwerze z wyższym budżetem zachowuje dwa FFprobe. Limity są konserwatywnym sufitem technicznym, nie limitami liczby nagrań. Zmniejszenie budżetu nie zabija trwających sond; nowy budżet obowiązuje przy kolejnej fali.
- `archive.py`: zakres konkretnej kamery zapisuje partie pod współdzieloną domeną archive i wyłącznym wierszem danej kamery, z oddzielną krótką rezerwacją trwałego highwater i jednym wielowierszowym INSERT. Ten sam porządek blokad co publikacja 3.0.15. Niezmienione pliki zachowują ścieżkę bez zapisu, ponowna weryfikacja fizyczna nadal obowiązuje. Wyłączne blokady pełnego uzgadniania, ochrony i końcowego usuwania brakujących wpisów pozostają. Niezależne kamery nie są już serializowane przez historyczny zapis całej partii. Faktyczna równoległość i plany InnoDB wymagają odbioru.

## Rotacja

- `rotation_preparation.py`, `workers.py`, `cli.py`: proces retention w trybie ciągłym ma jedną niezależną kolejkę przygotowania (jedna aktywna strona do 16 plików, bez nieograniczonego bufora). Powyżej minimum przekazuje partię do niezależnego workera i nie czeka na zakończenie FFprobe. Po odroczeniu brakującego indeksu próba zgłoszenia najstarszego pliku następuje po zwolnieniu jego FD. Worker sprawdza aktualny mount, fingerprint, wiek, aktywność i blokadę, indeksuje na własnym połączeniu. Następny cykl ponownie wyznacza fizyczną chronologię; przygotowany indeks nie daje samodzielnego prawa do usunięcia. Na zatrzymaniu usługi worker jest anulowany kooperatywnie i dołączany; pojedyncza sonda może nadal wymagać swojego timeoutu. Jednorazowe `--once` oraz stan poniżej minimum zachowują istniejącą synchroniczną ścieżkę awaryjną i wyprzedzające przygotowanie w ramach cyklu, żeby nie uzależniać pilnego odzysku od oczekującej strony. Nie gwarantuje to twardego cyklu 15 s przy dużym deficycie lub powolnych sondach. Brak limitu liczby usuwanych plików; parametry minimum i bufor nadal z panelu. Wszystkie ochrony, rezerwacje i durable intenty pozostają.
- `priority_index.py`: pierwsze otwarcie służy wyłącznie do uzyskania tożsamości. FD są zamykane przed odczytem istniejącego indeksu, a brakujące pliki otwierane ponownie i sprawdzane przed sondą. Aktywne, zmienione i już zaindeksowane pliki nie są utrzymywane otwarte przez długie przygotowanie innych kandydatów; nie blokują w ten sposób fizycznego zwolnienia bloków po unlink.

## Backup i eksport

- `backup.py`: maksymalnie dwa gotowe zadania różnych incydentów w jednej fali, wybór na podstawie `next_attempt`, `updated`, `created`, `id` i rozłączności `incident_id`. Zadania jednego incydentu zachowują dotychczasową sekwencyjność. Łączna liczba transferów pozostaje 1-4 w ramach istniejącego międzyprocesowego budżetu backup/eksport, nie 4 na incydent. Każdy incydent ma własne połączenie MariaDB, transfery nadal osobne; istniejąca wspólna pula maks. czterech sesji transportowych, deduplikacja, manifesty i ochrona bez zmian. Fala dołącza wszystkie zadania przed odzyskiwaniem niepewnych rezerwacji; pojedyncza awaria nie anuluje innych transferów. `--once` zachowuje jeden incydent. Nie jest to scheduler bez barier między falami.
- `export_reservations.py`: automatyczne sprzątanie terminalnych i nieistniejących zadań do 4 stron po 128 znaczników na cykl konserwacyjny, z osobną transakcją każdej strony. Rezerwacje queued/running (również odroczonych eksportów) są nadal zachowane; dotychczasowa kontrola wygasłych lease zostaje. Nie usuwać rezerwacji ręcznie przy aktywnych zadaniach.

## Diagnostyka InnoDB (tylko odczyt)

```bash
mariadb sunhill_nvr < scripts/database_audit.sql
```

Nowa część raportuje estymowane rozmiary `DATA_LENGTH`, `INDEX_LENGTH`, `DATA_FREE`, udział raportowanego wolnego miejsca, `innodb_file_per_table`, `innodb_page_size`, `max_connections`, `Threads_connected`, `Max_used_connections`, `Threads_running` i strony buffer pool. `DATA_FREE` nie dowodzi fragmentacji ani ilości bajtów możliwych do odzyskania przez OS. Może dotyczyć współdzielonego tablespace; nie sumować go automatycznie. Brak automatycznego OPTIMIZE/ALTER, brak modyfikacji parametrów MariaDB. Limit 100 połączeń zadeklarowany przez użytkownika należy potwierdzić na serwerze; nie zakładamy jego aktualnej wartości ani nie gwarantujemy wystarczalności przy wszystkich obciążeniach.

```bash
mariadb -e "SHOW VARIABLES LIKE 'max_connections'; SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Max_used_connections','Threads_running');"
```

## Wyniki i bramka odbioru

`PYTHONPATH=src python -m pytest -q`: 588 zaliczonych, 107 pominiętych, 194 podtesty zaliczone (52,07 s), 0 błędów. Testy celowane 48 zaliczonych, 4 pominięte, 4 podtesty. JavaScript: browser_smoke, archive_watchdog, sync_seek, live_recovery 4/4. Kompilacja Python, składnia Bash i macierz wymagań (80 pozycji, 75 K, 5 C) poprawne. Testy lokalne sprawdzają m.in. różne sesje modelowane, współbieżność wątków, budżety, FD i blokady plików, zachowanie checkpointów w dotychczasowych scenariuszach oraz bounded cleanup. Pierwszy przebieg regresji ujawnił test z atrapą cleanup bez liczbowej wartości zwrotnej; uzupełniono atrapę, końcowa regresja zaliczona.

Cztery nowe obowiązkowe przypadki `tests/test_mariadb_backend_316.py` (równoległe commity zakresów kamer, checkpoint przy zajętej kamerze, rozłączne incydenty i budżet, sprzątanie rezerwacji) nie zostały uruchomione. W kontenerze brak mariadbd, konektora Python i systemd. Wywołanie runnera zatrzymało się na bramce systemctl; nie obchodzono jej. Nie jest to odbiór rzeczywistej MariaDB ani Ubuntu. Wymagane są rzeczywiste zadania CI Ubuntu 26.04, odbiór MariaDB i długotrwały test wszystkich usług, w tym zapełnienie, restart bazy, rotacja podczas odbudowy, backup i eksport podczas zapisu.

Na odizolowanej VM Ubuntu, bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.16.sha256
tar -xzf sunhill-nvr-3.0.16.tar.gz
cd sunhill-nvr-3.0.16
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner wymaga zainstalowanych MariaDB, konektora i zależności testowych; tworzy losowe schematy. Nie uruchamiać go na produkcyjnym NVR. Nie uznawać wydania za stabilne na podstawie testów lokalnych.

## Aktualizacja po pozytywnym odbiorze

Ze zgodnej instalacji 3.x ze schematem 1, także bez instalowania wersji pośrednich. Zachować kopię bazy i konfiguracji, sprawdzić wolne miejsce, nie uruchamiać dwóch instancji na tym samym archiwum.

```bash
sha256sum -c sunhill-nvr-3.0.16.sha256
tar -xzf sunhill-nvr-3.0.16.tar.gz
cd sunhill-nvr-3.0.16
bash install.sh --update
```

```bash
readlink -f /opt/sunhill-nvr/current
mariadb sunhill_nvr -e "SELECT JSON_PRETTY(value) FROM system_settings WHERE \`key\` IN ('archive_index_status','rotation_last_cycle_3_0_10');"
journalctl -u sunhill-index.service -u sunhill-retention.service -u sunhill-backup.service --since '30 minutes ago' --no-pager
```

Kolejny etap: 3.1.0 jako stabilizacja i odbiór, nie nowe funkcje. Pozostają testy produkcyjnej współbieżności, tuning na pomiarach oraz ewentualna naprawa konkretnych wadliwych MP4 na kopii. Panel monitoringu odłożony. Brak publikacji zdalnej.
