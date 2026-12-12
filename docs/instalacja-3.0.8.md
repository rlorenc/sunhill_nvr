# Sunhill NVR 3.0.8 - aktualizacja istniejącej instalacji 3.x

Niezweryfikowany kandydat wydajnościowy na bazie 3.0.7 (501389b2f527bd54b89907107618127fe2bfc09e). Najpierw odbiór na izolowanej VM i pełne CI Ubuntu. Zachowuje MariaDB/InnoDB, 48 tabel, rewizję schematu 1, wszystkie kamery, konfigurację, archiwum, backupy, HA oraz segmenty 900 s. Brak migracji DDL i reinstalacji. Aktualizator wykonuje kopię bazy i konfiguracji oraz kontroluje stan usług. Nie uruchamiać drugiej instancji na tym samym archiwum.

```bash
sha256sum -c sunhill-nvr-3.0.8.sha256
tar -xzf sunhill-nvr-3.0.8.tar.gz
cd sunhill-nvr-3.0.8
bash install.sh --update
```

## Zmiany

- Rotacja według bieżących `minimum_free` i `free_buffer`, kontrola co 15 s, krok 10% mniejszej dodatniej wartości, bez limitu liczby plików lub 1 GB. Zachowany awaryjny próg i pomiar rzeczywistego miejsca po każdym usunięciu.
- Aktywna rotacja: strumienie kandydatów z istniejących indeksów `(camera, utc_first)` i `(camera, utc_second)`, strony 64 rekordów, scalanie UTC, sortowanie remisów po ścieżce. Liczba usuwanych plików nie jest limitowana stroną. Zwykła rotacja nie musi listować wszystkich plików dysku; przy wyczerpaniu indeksu lub rozbieżności czasu pozostaje pełne listowanie. Podgląd nadal kompletny i niedestrukcyjny. Indeks jest wskazówką; bez świeżej zgodności tożsamości, wieku, ochrony, otwarcia, montowania i blokady nie ma usunięcia. Porządek kandydatów zależy od prawidłowości indeksu; pełne uzgadnianie nadal potrzebne.
- `system_settings` zawiera wewnętrzne intenty `rotation-metadata:...` zapisywane transakcyjnie przed unlink; nie zmienia to schematu i nie jest ustawieniem panelu. Ponowienie po awarii sprawdza aktualny katalog magazynu, fizyczną nieobecność pliku i niezmienioną tożsamość indeksu. Intenty innego magazynu nie upoważniają do kasowania danych i pozostają do diagnostyki. Nie kasować kolejki ręcznie.
- Retencja metadanych: zakres UTC faktycznie usuniętego nagrania, uwzględnia obie możliwe godziny przy DST i maksymalną prawidłową długość indeksowanego segmentu 86400 s. Dane HA i otwarte zdarzenia zachowane. Transakcje do 100 rekordów, budżet 3 s sprawdzany pomiędzy intentami i partiami (nie jest to sztywny timeout pojedynczego SQL). Ponawianie w kolejnych cyklach także bez usuwania MP4. Grace 2 h pozostaje. Pełne uzgadnianie nadal co 6 h.
- Przyrostowa kontrola czterech dni co 300 s zamiast 60 s; żądania ręczne nadal sprawdzane co 60 s. Publikacja i trwały Deferred Index działają na bieżąco, niezależnie od skanów. Pliki dodane z zewnątrz lub bez trwałego hintu mogą być widoczne do kilku minut później. Pełne uzgadnianie zachowuje generację; skan niepełny nie aktualizuje niezmienionych wpisów i nie bierze wtedy globalnej blokady zapisu.
- Chwilowa blokada rotacji powyżej ustawionego minimum daje log `Rotation deferred by archive contention`, nie fałszywy alarm `rotation_blocked`. Niedobór miejsca poniżej minimum i faktyczne wyczerpanie kandydatów nadal raportowane.
- Audyt 48 tabel oraz `scripts/database_audit.sql` (tylko odczyt danych; zmienne sesyjne EXPLAIN). Brak nowej polityki wieku backupów, eksportu, audytu i zdarzeń HA. Brak automatycznego OPTIMIZE TABLE. Nie zmieniono domenowych blokad, liczby workerów backupu/eksportu ani puli połączeń; krótsze zakresy pracy i mniej transakcji zamiast usuwania zabezpieczeń.

## Odbiór na izolowanej VM (nie na serwerze produkcyjnym)

```bash
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner tworzy wyłącznie losowe schematy testowe i konto DML. Wymaga MariaDB, rzeczywistego konektora i braku uruchomionych usług Sunhill. Dwa nowe scenariusze InnoDB są obowiązkowe. Wykonać również pełne zadania CI Ubuntu 26.04.

## Pomiar przed i po aktualizacji

```bash
mariadb sunhill_nvr < scripts/database_audit.sql
systemctl --failed
systemctl show sunhill-recorder.service sunhill-activity.service sunhill-retention.service sunhill-index.service mariadb.service -p Id -p ActiveState -p NRestarts
journalctl --utc -u sunhill-recorder.service -u sunhill-activity.service -u sunhill-retention.service -u sunhill-index.service --since '30 minutes ago' --no-pager
lslocks -o PID,COMMAND,TYPE,MODE,PATH | grep -Ei 'sunhill|archive'
df -h /home/store
mariadb sunhill_nvr -e 'SELECT `key`,value FROM system_settings WHERE `key` IN ("minimum_free","free_buffer");'
ps -eo pid,comm,pcpu,pmem,args --sort=-pcpu | head -n 20
```

Jeżeli dostępny jest sysstat, dodatkowo `iostat -xz 1 10` i `pidstat -dur 1 10`. Porównać w takich samych okresach aktywnej rotacji, publikacji i indeksacji. Liczniki MariaDB są kumulacyjne od startu serwera; porównywać przyrosty przy podobnym obciążeniu. Rozmiary tabel InnoDB są przybliżone i nie muszą od razu spadać po DELETE. Nie wykonywać OPTIMIZE TABLE na produkcji bez osobnego planu. Sprawdzić najnowsze nagrania wszystkich kamer, brak nowych luk, podgląd pełnej rotacji, działanie ochrony oraz kolejkę HA. Obserwować co najmniej dwa pełne cykle publikacji (2 x 900 s), aktywną rotację i ponawianie kolejki metadanych. Brak gwarancji konkretnego przyspieszenia bez pomiarów.

Szczegóły: [audyt wszystkich tabel i blokad](audyt-mariadb-3.0.8.md).
