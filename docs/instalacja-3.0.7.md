# Sunhill NVR 3.0.7 - aktualizacja istniejącej instalacji 3.x

Niezweryfikowany kandydat wydajnościowy na bazie 3.0.6. Najpierw odbiór na izolowanej VM i pełne CI Ubuntu. Zachowuje MariaDB, rewizję schematu 1, kamery, konfigurację, archiwum, backupy, HA oraz segmenty 900 s. Nie wymaga reinstalacji. Użyj wyłącznie standardowego aktualizatora, który wykonuje kopię bazy i konfiguracji oraz kontroluje stan usług. Nastąpi krótka przerwa w działaniu usług; nie uruchamiaj drugiej instancji na tym samym archiwum.

```bash
sha256sum -c sunhill-nvr-3.0.7.sha256
tar -xzf sunhill-nvr-3.0.7.tar.gz
cd sunhill-nvr-3.0.7
bash install.sh --update
```

Po aktualizacji jako root:

```bash
systemctl --failed
systemctl show sunhill-recorder.service sunhill-activity.service sunhill-retention.service sunhill-index.service mariadb.service -p Id -p ActiveState -p NRestarts
journalctl --utc -u sunhill-recorder.service -u sunhill-activity.service -u sunhill-retention.service -u sunhill-index.service --since '30 minutes ago' --no-pager
lslocks -o PID,COMMAND,TYPE,MODE,PATH | grep -Ei 'sunhill|archive'
df -h /home/store
mariadb sunhill_nvr -e 'SELECT `key`,value FROM system_settings WHERE `key` IN ("minimum_free","free_buffer");'
mariadb sunhill_nvr -e "SELECT name,state,FROM_UNIXTIME(changed_at) AS changed FROM system_health WHERE name LIKE 'recorder_publish:%' ORDER BY name; SELECT state,COUNT(*) AS n FROM pending_notifications GROUP BY state;"
ps -eo pid,comm,pcpu,pmem,args --sort=-pcpu | head -n 15
```

Sprawdź poprawność najnowszych plików w archiwum i nagrywanie wszystkich kamer, nie tylko status usług. Po sprawdzeniu stanu i kolejki przywróć powiadomienia HA. Nie kasuj kolejki ani `system_health`, nie wyłączaj helpera. Obserwuj minimum dwa pełne cykle publikacji (2 x 900 s) przy aktywnej rotacji. Log `Recording publication deferred` opisuje chwilowe odroczenie; `Recording publication delayed` opisuje utrzymujący się problem; `Recording publication failed` to faktyczny błąd. Jeżeli nadal występują alarmy, zachowaj pełne logi i wyniki poleceń, sprawdź stan miejsca względem skonfigurowanego progu. Brak gwarancji konkretnego spadku CPU na produkcji. Kontrola `/proc` i świeża weryfikacja przed usunięciem nie są wyłączane.

Odbiór lokalny: patrz CHANGELOG.md. Brak odbioru realnej MariaDB i Ubuntu dla tej wersji. Na izolowanej VM bez działającej produkcyjnej instancji NVR można wykonać `sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm`; nie uruchamiaj tego na produkcji.

## Porównanie obciążenia

Przed i po aktualizacji zbierz poniższe liczniki w porównywalnym oknie czasu (podobna liczba kamer, stan indeksowania, rotacja). Porównuj przyrosty, nie wartości skumulowane; restart MariaDB zeruje liczniki. Liczniki dotyczą całego serwera MariaDB.

```bash
mariadb sunhill_nvr -e "SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Threads_running','Innodb_row_lock_waits','Innodb_row_lock_time','Innodb_deadlocks','Slow_queries','Com_select','Com_insert','Com_update','Com_delete');"
```

W logach indeksatora szukaj `Archive index batch slow` (czas obejmuje również oczekiwanie na blokady). Sprawdź najnowsze segmenty wszystkich kamer, brak nowych luk, statusy HA, kolejkę indeksu, odtwarzanie i backup. Nie wymuszaj rotacji na produkcji na potrzeby testu. Porównaj CPU, czas indeksacji i obciążenie dysku przy podobnych warunkach; brak gwarancji konkretnego przyspieszenia. Zachowano globalne blokady chroniące archiwum.

## Rotacja przyrostowa

Kontrola co 15 s od zakończenia poprzedniego cyklu; minimum i bufor są pobierane z MariaDB przy każdym cyklu. Przy dodatnim buforze krok = 10% mniejszej z dodatnich wartości minimum i bufora (minimum 1 B); przy zerowym buforze krok 0. Próg = minimum + bufor - krok, cel pełny = minimum + bufor. Przykład: minimum 100 GB, bufor 50 GB, krok 5 GB, próg 145 GB, cel 150 GB. Cel pojedynczego cyklu = co najmniej minimum i jeden krok ponad aktualny stan, ograniczony pełnym celem; jeżeli osiąga próg startu, uzupełnia pełny bufor. Poniżej awaryjnego progu recordera (mniejsza z minimum i 10 GB, co najmniej 1 B) odzyskuje pełny cel bez limitu. Brak limitu liczby plików, po każdym usunięciu pomiar realnie dostępnego miejsca. Zmiana konfiguracji działa od kolejnego cyklu, bez restartu. Nie wymuszaj rotacji na produkcji. Podgląd nadal pokazuje pełną planowaną rotację.

Indeks usuwany po każdym unlink; retencja odpowiadających metadanych odbywa się w partiach 100 zamiast 500. Pełny skan uzgadniający pozostaje co 6 h, a odroczone przez blokadę sprzątanie może czekać na pełny skan. Nie ma `OPTIMIZE TABLE` ani gwarancji zmniejszenia fizycznych plików InnoDB. Aktywna rotacja nadal listuje wszystkie nagrania w celu zachowania porządku i bezpiecznej weryfikacji. Wzrost częstotliwości skanów może kosztować dodatkowe I/O; wymaga pomiaru. Nie ma gwarancji stałego 15-sekundowego czasu cyklu.

```bash
journalctl --utc -u sunhill-retention.service --since '1 hour ago' --no-pager
mariadb sunhill_nvr -e "SELECT id,FROM_UNIXTIME(created) AS at,state,before_bytes,after_bytes,files_count FROM rotation_history ORDER BY id DESC LIMIT 30;"
```

Szukaj `Rotation batch limited`, porównuj rzeczywiste odzyskane bajty, przyrost liczników blokad InnoDB, obciążenie I/O i liczbę operacji rotacji. Proporcja 10% jest decyzją implementacyjną; wymaga pomiaru na dysku docelowym. Nie zmieniono istniejącego awaryjnego progu recordera ani granicy rezerwacji backupu.
