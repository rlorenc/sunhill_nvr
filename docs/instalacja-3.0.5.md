# Sunhill NVR 3.0.5 - aktualizacja istniejącej instalacji 3.x

Niezweryfikowany kandydat wydajnościowy na bazie 3.0.4. Najpierw odbiór na izolowanej VM i pełne CI Ubuntu. Zachowuje MariaDB, rewizję schematu 1, kamery, konfigurację, archiwum, backupy, HA oraz segmenty 900 s. Nie wymaga reinstalacji. Użyj wyłącznie standardowego aktualizatora, który wykonuje kopię bazy i konfiguracji oraz kontroluje stan usług. Nastąpi krótka przerwa w działaniu usług; nie uruchamiaj drugiej instancji na tym samym archiwum.

```bash
sha256sum -c sunhill-nvr-3.0.5.sha256
tar -xzf sunhill-nvr-3.0.5.tar.gz
cd sunhill-nvr-3.0.5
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

Odbiór lokalny: 489 zaliczonych testów Python, 86 pominiętych, 184 podtesty zaliczone, 4/4 JS. Brak odbioru realnej MariaDB i Ubuntu dla tej wersji. Na izolowanej VM bez działającej produkcyjnej instancji NVR można wykonać `sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm`; nie uruchamiaj tego na produkcji.

## Porównanie obciążenia

Przed i po aktualizacji zbierz poniższe liczniki w porównywalnym oknie czasu (podobna liczba kamer, stan indeksowania, rotacja). Porównuj przyrosty, nie wartości skumulowane; restart MariaDB zeruje liczniki. Liczniki dotyczą całego serwera MariaDB.

```bash
mariadb sunhill_nvr -e "SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Threads_running','Innodb_row_lock_waits','Innodb_row_lock_time','Innodb_deadlocks','Slow_queries','Com_select','Com_insert','Com_update','Com_delete');"
```

W logach indeksatora szukaj `Archive index batch slow` (czas obejmuje również oczekiwanie na blokady). Sprawdź najnowsze segmenty wszystkich kamer, brak nowych luk, statusy HA, kolejkę indeksu, odtwarzanie i backup. Nie wymuszaj rotacji na produkcji na potrzeby testu. Porównaj CPU, czas indeksacji i obciążenie dysku przy podobnych warunkach; brak gwarancji konkretnego przyspieszenia. Zachowano globalne blokady chroniące archiwum.
