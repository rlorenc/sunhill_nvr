# Sunhill NVR 3.0.12 - adaptacyjne procesy pomocnicze

**Kandydat do odbioru.** Baza: 3.0.11, commit `8a614d97f73b17185d87cc4959c621083af7084f`. Zweryfikowano SHA-256 pakietu i zgodność wszystkich śledzonych plików z odtworzonym HEAD. Zachowano rewizję schematu 1 (48 tabel), API, konfigurację, HA, format MP4, 900 s na produkcji, ochronę nagrań, deduplikację i poprzednie poprawki rotacji/indeksacji. Panel monitoringu 3.0.13 odłożony bez terminu.

## Dopuszczanie pracy według obciążenia

`auxiliary_budget.py` czyta bieżące `minimum_free` i `free_buffer` z MariaDB, statvfs archiwum, liczbę dostępnych CPU (affinity), znormalizowany load 1 min, MemAvailable/MemTotal oraz PSI `some avg10` I/O. Nie wykonuje skanu archiwum, benchmarku, zapisu historii ani dodatkowego workera. Parametry dyskowe pochodzą z panelu. Granice współbieżności to bezpieczniki techniczne, nie limity rotacji, rozmiaru lub liczby nagrań.

- Przy wolnym zapasie, niskim obciążeniu i dostępnej telemetrii backup do 4 transferów (nie więcej niż dostępne CPU), eksport do 2 niezależnych zadań (2 przy co najmniej 4 CPU).
- Poniżej połowy skonfigurowanego bufora nad minimum albo przy umiarkowanej presji: backup do 2 transferów, eksport 1.
- Przy wolnym miejscu na poziomie minimum lub niższym albo silnej presji: backup 1 (zachowany dotychczasowy awaryjny próg zatrzymujący upload), nowe eksporty czekają. Jeden slot backupu ma znaczenie, ponieważ udane przesłanie może zwolnić ochronę oryginału i pomóc rotacji.
- Przykładowe progi presji: load/CPU 0,65 i 1, dostępny RAM 20% i 10%, PSI I/O some avg10 8% i 20%. To konserwatywne wartości początkowe, nie pomiar produkcji i nie limity IOPS/B/s. Brak danych ogranicza równoległość; błąd statvfs daje budżet 1/0. PSI dotyczy całego systemu, nie konkretnego dysku. Budżet jest ponownie obliczany przed każdą partią backupu oraz podczas dopuszczania eksportów; nie wywłaszcza działających transferów wyłącznie na podstawie CPU/PSI.

## Backup

`backup.py`: rozmiar partii i puli wynika z budżetu; singleton procesu, trwałe rezerwacje, kolejność incydentów, idempotencja, SHA256, weryfikacja zdalna, protokoły i retry zachowane. Przejściowe `StoragePressure`, `RetentionBusy`, `SegmentBusy` odraczają segment (2 s) bez podbijania licznika prób; jeżeli cała partia odroczona, stan waiting bez alarmu o awarii transferu. Poprzednie liczniki rzeczywistych błędów zachowane. Nadal obowiązuje istniejący deadline oraz awaryjny próg wolnego miejsca (próg recordera + 1 GB) i sprawdzanie aktywności, montowania oraz ochrony. Nie wprowadzono ponownego użycia sesji FTP/SFTP, limitera pasma ani nowego transferu pomiędzy incydentami równocześnie; do czterech transferów w jednym zadaniu jak dotąd, teraz adaptacyjnie.

## Eksport

- `cli.py`: pula do 2 slotów, każdy z własnym połączeniem MariaDB i dzierżawą. Harmonogram dopuszcza wolny slot niezależnie od długiego drugiego zadania, co 3 s; nie wykonuje transakcji claim przy pustej kolejce. `jobs.claim` sprawdza limit aktywnych zadań pod istniejącą blokadą domeny `export`. Domyślne wywołanie pojedynczego claim pozostaje zgodne. Jedno zadanie może być przypisane tylko do jednego tokena; `complete`, `reserve_result`, heartbeat, anulowanie, ACL, cleanup i ochrona przed niepewnym commit pozostają. Brak nowych statusów bazy.
- `export_service.py`: współdzielona blokada archiwum nabywana nieblokująco przed claim; konflikt nie zużywa dzierżawy zadania. Zachowano blokadę całego eksportu, aby przyszłe fragmenty planu nie zostały usunięte podczas kodowania. Przy spadku wolnego miejsca do minimum albo zatrzymaniu usługi, przy najbliższym sprawdzeniu postępu eksport przerwie kodowanie, posprząta własne tymczasowe dane i spróbuje oddać aktywne, nieanulowane zadanie do kolejki na tym samym tokenie (`jobs.defer`). Nie usuwa oryginałów ani wyników wcześniej zakończonych zadań. Nie ponawia automatycznie operacji o nieznanym wyniku commit; istniejąca obsługa wygasłej dzierżawy i cleanup zostają. Jeżeli po zwolnieniu blokady normalna rotacja usunie potrzebne fragmenty, następna próba może nie znaleźć tych nagrań. Zmiana ochrony długoterminowej wybranego zakresu wymagałaby odrębnej rezerwacji i nie została wprowadzona.
- Dwa aktywne eksporty mogą nadal blokować wyłączną blokadę rotacji do najbliższego sprawdzenia postępu i zejścia z presji. FFmpeg sprawdza co około 1 s w czasie kodowania, lecz FFprobe może czekać do 60 s, planowanie i zapytania też nie są natychmiastowo przerywalne. Nie jest to gwarantowany czas zwolnienia blokady. Priorytet miejsca nie zastępuje testu na rzeczywistym 11 TB.
- `media.py`: dla workerów kolejki liczba wątków kodera/filtra wyliczana z CPU/slotów, 1-4 na koder, montaż maks. 2; 1 wątek na jawnie ograniczony dekoder źródła. Nie jest to globalny limit wszystkich wątków FFmpeg. Bez zmian kodeków, jakości CRF, cięć, audio, montażu i formatów. Bez zmian domyślnych wywołań publicznych funkcji media, poza nową opcjonalną wartością.

## Priorytety systemd

| Usługa | Nice | CPUWeight | IOWeight |
| --- | ---: | ---: | ---: |
| recorder | 0 | 300 | 300 |
| retention | 0 | 200 | 200 |
| backup | 5 | 50 | 50 |
| export | 8 | 40 | 40 |

Względne wagi, nie kwoty CPU/pasma. Efekt zależy od aktywnych kontrolerów cgroup, schedulera i fizycznego układu dysków; test renderowania jednostek nie zastępuje pomiaru na Ubuntu. Jednostki są regenerowane w standardowym aktualizatorze; nie edytować ich ręcznie. Bez zmian priorytetów live, sieci, MariaDB i pozostałych usług.

## Wyniki lokalne

562 zaliczone, 96 pominiętych, 194 podtesty zaliczone (68,47 s), JavaScript 4/4. Kompilacja Python, składnia Bash i `git diff --check` poprawne. Test rzeczywistego FFmpeg z ograniczeniem wątków, test nabycia/zwolnienia flock oraz modelowany scheduler dwóch niezależnych połączeń zaliczone. Dwa nowe scenariusze InnoDB pominięte lokalnie z braku MariaDB i konektora; nie wykonano odbioru Ubuntu i produkcyjnego archiwum.

## Odbiór i aktualizacja

Na osobnej VM Ubuntu z MariaDB, konektorem Python, FFmpeg i bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.12.sha256
tar -xzf sunhill-nvr-3.0.12.tar.gz
cd sunhill-nvr-3.0.12
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Dwa nowe obowiązkowe scenariusze natywne: konkurencyjny claim, limit 2, oddanie zadania, anulowanie i stary token; backup z budżetem 1/2 i odroczeniem StoragePressure. Nie uruchamiać runnera na produkcji. Pozytywny odbiór wymaga dodatkowo CI Ubuntu (verify, install-smoke, default-install) oraz długotrwałego testu równoczesnej pracy recordera, rotatora, indeksatora, dwóch eksportów i backupu, zmiany minimum/bufora i restartów MariaDB/workerów. Wymaga sprawdzenia na kopii archiwum, czy rotacja odzyskuje miejsce z odpowiednim wyprzedzeniem. Po odbiorze i kopii bazy oraz konfiguracji, standardowa aktualizacja z kompatybilnego 3.x, bez reinstalacji i migracji DDL:

```bash
bash install.sh --update
```

## Diagnostyka po aktualizacji

```bash
readlink -f /opt/sunhill-nvr/current
systemctl show sunhill-recorder.service sunhill-retention.service sunhill-backup.service sunhill-export.service -p Nice -p CPUWeight -p IOWeight
journalctl -u sunhill-export.service -u sunhill-backup.service -u sunhill-retention.service --since '30 minutes ago' --no-pager
mariadb sunhill_nvr -e "SELECT id,status,progress,lease_until,error FROM export_jobs ORDER BY id DESC LIMIT 20;"
mariadb sunhill_nvr -e "SELECT job_id,COUNT(*) AS transfers,SUM(read_bps) AS bytes_per_second FROM backup_progress GROUP BY job_id;"
cat /proc/pressure/io
```

`backup_progress` może chwilowo zawierać rekordy po nieczystym restarcie, dopóki singleton nie odzyska rezerwacji. Nie usuwać ręcznie rekordów ochrony, claimów, hintów i intentów. Nadal otwarte są odbiór produkcyjny, redukcja globalnych blokad z 3.0.10, rzeczywiste naprawy historycznych MP4 i format metadanych z 3.0.11, pomiary przepustowości i kosztu CPU/RAM. Nie rozpoczęto 3.0.13.
