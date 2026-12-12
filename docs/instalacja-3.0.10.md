# Sunhill NVR 3.0.10 - rotacja i współbieżność MariaDB

**Kandydat do odbioru, nie wydanie produkcyjnie zweryfikowane.** Baza: 3.0.9, commit `77d71aea54b73a264d069effdcb3f03e4c234a6e`. Zakres łączy dawną 3.0.10 i 3.0.12. Panel wydajności odłożony bez terminu. Zachowano schemat 1 (48 tabel), API (opcjonalne rozszerzenie statusu rotacji), konfigurację kamer, 900 s, HA, backupy, trwałe intenty oraz dotychczasowe mechanizmy bezpieczeństwa.

## Mechanizmy

- Rotator strumieniuje fizyczne katalogi według UTC. Gdy brakuje zgodnego wpisu, weryfikuje tożsamość i aktywność zamkniętego MP4, sonduje FFprobe poza globalną blokadą archiwum, indeksuje i ponownie kontroluje ochronę, aktywność, montowanie i tożsamość przed usunięciem. Niedostępna baza, nierozpoznawalny plik lub niepewność nie są zgodą na usunięcie. Zachowana ręczna ochrona, dotychczasowy awaryjny wyjątek rezerwacji backupu oraz blokady otwartych plików. Powyżej minimum najstarszy nierozstrzygnięty kandydat może odroczyć rotację; poniżej minimum dopuszczalne są kolejne bezpieczne pliki. To nie jest gwarancja odzyskania miejsca, gdy brakuje bezpiecznych kandydatów.
- Priorytetowe strony po 16 kandydatów, do dwóch równoległych sond, jedna transakcja dla zweryfikowanej partii; limit strony nie jest limitem usuwanych plików. FFprobe do 10 s na próbę, cache nieudanych sond per tożsamość pliku przez 300 s, nie dotyczy błędów DB. Zapis identyfikatorów w jednej transakcji z przydziałem zakresu highwater i zbiorczym upsert tożsamości/audio. Zachowano finalną kontrolę każdego pliku.
- Minimum i bufor odczytywane z panelu. Poniżej minimum cel cyklu uwzględnia rzeczywisty deficyt i dynamiczny krok, ograniczony pełnym celem; dodatkowa rezerwa oparta na oszacowanym zużyciu od ostatniego cyklu. Przykład bez dodatkowej rezerwy: 1100 GB minimum, 500 GB bufor, 977 GB wolne, cel pierwszego cyklu 1223 GB, czyli odzysk 246 GB netto. Docelowo 1600 GB; próg 1550 GB. Pomiar rzeczywiście wolnego miejsca po unlink. Kontrola co 15 s między cyklami, a nie gwarantowany czas ukończenia cyklu.
- Po utracie sesji MariaDB nie ma automatycznego replay niepewnej transakcji ani unlink. Diagnostyka na nowym połączeniu, jeśli dostępne; kolejna iteracja otwiera nową sesję. Trwałe intenty uzgadniają wcześniej rozpoczęte operacje. Przy niedostępnej bazie rotator nie usuwa w ciemno.
- Deferred Index: dwie niezależne sesje, rozłączne okna kolejki trwałej, transakcje stron po 16, potwierdzenie tylko po commit i kontroli tożsamości hintu. Activity Helper: maksymalnie dwa równoczesne żądania odczytu, bez cache wyników aktywności. Indeksacja ograniczona do wskazanej kamery nie odczytuje audio pozostałych kamer.
- Status cyklu `rotation_last_cycle_3_0_10` (system_settings) oraz opcjonalne pole `cycle` w istniejącym API rotacji: postęp, odroczenie, blokada, błędy sond, brak indeksu, aktywność, ochrona i zmiana tożsamości. Stan postępu/krótkiego odroczenia nie tworzy nowego alarmu HA; rzeczywisty brak kandydatów i stan awaryjny nadal alarmują. Przy trwałym konflikcie poniżej minimum eskalacja po około 60 s od pierwszego odroczenia. Nie zastępuje to pełnego monitoringu.
- Zachowano usuwanie pustych katalogów, wznawianie historycznego indeksowania i kolejkę metadanych. Retencja historycznych metadanych nadal zależy od ukończonego, wiarygodnego przebiegu indeksacji.

## Audyt blokad i ograniczenia

`archive` nadal serializuje mutacje indeksu, wspólny highwater ID, ochronę i operacje uzgadniania. Zamiast nieudowodnionej zamiany na blokady per kamera skrócono liczbę i zakres transakcji, sondy poza wyłączną blokadą. `authorization`, `backup`, `export` zachowane z uwagi na spójność uprawnień, rezerwacji, stanów zadań oraz historii. Istniejące blokady per kamera analityki zachowane. Niezależne sesje Deferred Index nie oznaczają równoczesnych commitów tej samej domeny. Nie dodano puli połączeń; bez pomiarów brak uzasadnienia kolejnego współdzielonego zasobu. `scripts/database_audit.sql` rozszerzony o plany zapytań używanych w rotacji; nie zmieniano indeksów DDL bez rzeczywistego EXPLAIN. Nie wykonano pomiaru czasu blokad, realnego tempa odzyskiwania miejsca ani odbioru produkcyjnego.

## Odbiór i aktualizacja

Na osobnej VM Ubuntu z MariaDB, konektorem Python, FFmpeg i bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.10.sha256
tar -xzf sunhill-nvr-3.0.10.tar.gz
cd sunhill-nvr-3.0.10
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Obowiązkowe nowe scenariusze rzeczywistego InnoDB: pusty indeks z rezerwacją backupu i odzyskiwaniem miejsca oraz zerwane połączenie. Nie uruchamiać runnera na produkcji. Wymagany także odbiór CI Ubuntu (verify, install-smoke, default-install) i rzeczywista równoległa rotacja, indeksacja i nagrywanie na kopii archiwum; sprawdzić restart bazy w trakcie cyklu, ochronę plików, wznowienie intentów oraz tempo netto. Po pozytywnym odbiorze standardowa aktualizacja z kompatybilnego 3.x, bez migracji DDL:

```bash
bash install.sh --update
```

## Diagnostyka po aktualizacji

```bash
readlink -f /opt/sunhill-nvr/current
systemctl --failed
journalctl -u sunhill-retention.service -u sunhill-index.service --since '30 minutes ago' --no-pager | tail -n 100
mariadb sunhill_nvr -e "SELECT JSON_PRETTY(value) FROM system_settings WHERE \`key\`='rotation_last_cycle_3_0_10';"
mariadb sunhill_nvr -e "SELECT JSON_PRETTY(value) FROM system_settings WHERE \`key\`='archive_index_status';"
```

Nie wyłączać rotatora ani nie usuwać ręcznie trwałych hintów, intentów i checkpointów indeksacji. Kolejny zakres 3.0.11: nagrywanie/PTS/DTS, indeksacja/retencja danych; 3.0.12: backup, eksport i pozostałe workery. Panel monitoringu nie jest obecnie planowany do realizacji.

## Wyniki lokalne

544 testy zaliczone, 91 pominiętych, 194 podtesty zaliczone (51,65 s), 4/4 testy JavaScript, kompilacja Python i składnia Bash poprawne. Brak serwera MariaDB i konektora w środowisku roboczym; nie wykonano odbioru InnoDB ani rzeczywistego CI Ubuntu.
