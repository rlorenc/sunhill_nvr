# Sunhill NVR 3.0.9 - odbudowa indeksu i bezpieczna rotacja

**Niezweryfikowany kandydat.** Baza kodu: 3.0.8 (`0f7e73cae2a8858cc1e698da286227b2837e6b21`). Produkcja użytkownika raportowała 3.0.3, stan indeksu `error/RetentionBusy`, częściową historię kamer i powtarzające się ostrzeżenia długości MP4. Nie instalować 3.0.8 na tym archiwum. Najpierw odbiór 3.0.9 na izolowanej VM i pełne CI Ubuntu. Zachowano MariaDB/InnoDB, 48 tabel, rewizję schematu 1, MP4, 900 s, kamery, konfigurację, HA, backupy oraz dotychczasowe mechanizmy bezpieczeństwa. Bez migracji DDL.

## Zmiany

- Zapis partii indeksu ponawia wyłącznie uzyskanie blokady `archive`/`index-mutations` (od 50 ms do 500 ms, do 20 s). Przez czas oczekiwania nie ma transakcji zapisu. Nie powtarza automatycznie transakcji o nieznanym wyniku. Po wyczerpaniu czasu `RetentionBusy` odkłada jednostkę pracy, nie kończy całego zadania.
- Indeks historyczny jest podzielony na jednostki kamera/dzień, od najstarszej daty z przeplotem kamer. Trwały plan, zakończone jednostki, błędy, liczniki i identyfikator magazynu zapisane w `archive_index_status` w MariaDB. Po restarcie nie powtarza zakończonych dni; niedokończony dzień może zostać ponownie przejrzany, ale wcześniej zatwierdzone niezmienione pliki nie wymagają FFprobe. Zablokowany dzień wraca na koniec kolejki; trzy kolejne blokady odraczają przebieg. Błędy innych dni nie zatrzymują pozostałych. Po rzeczywistych błędach lub pominiętych plikach stan `error/IncompleteScan`; automatyczne pełne zadanie wraca do nieukończonych zakresów (odstęp 300 s), ręczny Start w tym samym zakresie również. Wznowienie pauzy w tym samym zakresie zachowuje plan. Zmiana magazynu odrzuca stary plan. Panel pokazuje bieżącą kamerę i datę oraz liczbę zakończonych jednostek; szczegółowy postęp per kamera znajduje się w `camera_progress` w JSON.
- Po zakończeniu pełnego zadania: sprawdzenie nowych katalogów dat, uzgodnienie faktycznie nieobecnych wpisów w partiach 64 rekordów, ponowna weryfikacja braku pliku pod blokadą. Bez ponownego FFprobe całego archiwum. Retencja metadanych po pełnym, udanym przebiegu; wcześniej trwałe intenty zostają zachowane. Klucz `archive_coverage_3_0_9` jest wewnętrznym znacznikiem ukończonego przebiegu i magazynu, nie dowodem zewnętrznej kompletności. Nie importować zewnętrznych historycznych nagrań do już przeskanowanych dni podczas odbudowy.
- Rotacja nie polega na niekompletnym indeksie przy wyborze chronologii. `physical_candidates` czyta strukturę katalogów dat i najstarsze nakładające się okno dni, scala według UTC z bezpiecznym ograniczeniem offsetu poniżej 24 h; nie listuje wszystkich MP4 przy normalnym osiągnięciu celu. Przy dużym deficycie lub braku kwalifikujących się plików może przejść przez całe archiwum. Podgląd pozostaje pełny. Zachowano kod indeksowanego wyboru z 3.0.8, lecz nie jest używany w rotacji produkcyjnej do czasu niezależnego odbioru kompletności. Usunięcie nadal wymaga zgodności indeksu z fizyczną tożsamością. Powyżej skonfigurowanego minimum rotator odkłada operację przy najstarszym niezaindeksowanym pliku; poniżej minimum zachowuje możliwość usuwania najstarszych kwalifikujących się plików zaindeksowanych, aby ograniczyć ryzyko zatrzymania nagrywania. Oznacza to, że przy niedoborze miejsca starszy niezaindeksowany plik może pozostać. Niezależne ochrony nagrań i backupów pozostają. Cel bajtowy nadal dynamiczny na podstawie minimum i bufora panelu, kontrola co 15 s, brak limitu liczby plików.
- Po unlink pod istniejącą wyłączną blokadą archiwum `rmdir` sprząta puste katalogi DD/MM/RRRR do katalogu kamery. Katalog kamery i główny pozostają. Brak `rm -rf`, brak podążania za dowiązaniami i przechodzenia granic montowania. Plik utworzony współbieżnie uniemożliwia `rmdir`. Starsze puste katalogi są sprawdzane podczas pełnego indeksowania, a nie odrębnym pełnym skanem co 15 s. Zajęte blokady mogą odroczyć sprzątanie do następnego przebiegu. Skan toleruje zniknięcie katalogu wskutek legalnej rotacji.
- Ostrzeżenie `archive duration unresolved` pozostaje diagnostyką, nie dowodem na prawidłowy czas odtwarzania. W logach kamera .31 zgłaszała 7096-7157 s przy mtime wskazującym około 2-62 s. Powtórne ostrzeżenie dla identycznego pliku i odczytu jest ograniczone lokalnym cache (4096 wpisów na proces). Oryginały nie są przepisywane. Zachowana dotychczasowa konserwatywna polityka potwierdzania długości z rzeczywistej ścieżki wideo; bez potwierdzenia nie zgadujemy czasu. Nie rozwiązuje to samo w sobie anomalii PTS konkretnych MP4.

## Wyniki lokalne

532 testy zaliczone, 89 pominiętych, 190 podtestów zaliczonych; 4/4 JavaScript. Kompilacja Python, składnia Bash i macierz 80 pozycji (75 K, 5 C) poprawne. Nie są to wyniki odbioru MariaDB/Ubuntu ani fizycznego archiwum.

## Odbiór na izolowanej VM

```bash
sha256sum -c sunhill-nvr-3.0.9.sha256
tar -xzf sunhill-nvr-3.0.9.tar.gz
cd sunhill-nvr-3.0.9
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner wymaga prawdziwego MariaDB i braku uruchomionych usług Sunhill, tworzy wyłącznie losowe schematy testowe i konto DML. Nowy obowiązkowy scenariusz `test_native_index_checkpoint_survives_reconnect_and_busy_camera` wykonuje transakcje indeksu i checkpointu w InnoDB oraz nowe połączenie. FFprobe i konflikt kamery są symulowane w tym scenariuszu. Wykonać CI Ubuntu (verify, install-smoke, default-install) oraz długotrwały test równoległego zapisu/indeksacji/rotacji na kopii archiwum. Nie uruchamiać runnera na serwerze produkcyjnym. Lokalnie brak MariaDB, konektora i odbioru fizycznych 11 kamer.

## Aktualizacja po pozytywnym odbiorze

Ze zgodnej instalacji 3.x, także 3.0.3, bez reinstalacji. Standardowy aktualizator kopiuje bazę i konfigurację. Nie uruchamiać dwóch instancji na tym samym archiwum. Przed aktualizacją zapewnić kopię konfiguracji i bazy, zachować istniejące nagrania oraz sprawdzić rzeczywiste wolne miejsce. Nie usuwać danych ani nie wyłączać rotatora w celu wymuszenia odbudowy.

```bash
sha256sum -c sunhill-nvr-3.0.9.sha256
tar -xzf sunhill-nvr-3.0.9.tar.gz
cd sunhill-nvr-3.0.9
bash install.sh --update
```

Pełny automatyczny przebieg uruchamia się po starcie usługi, jeśli zadanie nie zostało wstrzymane. Jeżeli pełny indeks jest w stanie `paused`, w panelu wybierz wszystkie kamery, bez dat, i Start. Nie kasuj `archive_index_status`, `archive_coverage_3_0_9` ani `rotation-metadata:*`.

## Diagnostyka po aktualizacji

```bash
readlink -f /opt/sunhill-nvr/current
systemctl --failed
systemctl status sunhill-index.service sunhill-retention.service sunhill-recorder.service --no-pager
journalctl -u sunhill-index.service -u sunhill-retention.service --since '30 minutes ago' --no-pager | tail -n 150
mariadb sunhill_nvr -e "SELECT JSON_PRETTY(value) FROM system_settings WHERE \`key\`='archive_index_status';"
mariadb sunhill_nvr -e "SELECT c.slug AS camera,COUNT(r.id) AS recordings,MIN(r.local_time) AS oldest,MAX(r.local_time) AS newest FROM cameras c LEFT JOIN recordings r ON r.camera=c.slug GROUP BY c.slug ORDER BY c.slug;"
mariadb sunhill_nvr -e "SELECT \`key\`,value FROM system_settings WHERE \`key\` IN ('minimum_free','free_buffer','archive_coverage_3_0_9'); SELECT COUNT(*) AS rotation_metadata_pending FROM system_settings WHERE \`key\` LIKE 'rotation-metadata:%';"
```

Dla porównania z wcześniejszym pomiarem po zakończonym przebiegu policzyć fizyczne MP4 w każdym katalogu kamery i porównać zakresy dat, uwzględniając bieżące nagrania, rotację i nierozpoznane pliki. Sama równa liczba rekordów i plików nie dowodzi zgodności ścieżek. `IncompleteScan` oznacza konieczność sprawdzenia konkretnych jednostek `unit_errors`, nie powód do kasowania oryginałów. Błędy długości kontenerów badać oddzielnie read-only narzędziem `archive_time --date ... --camera ... --probe`, bez automatycznej zmiany MP4.
