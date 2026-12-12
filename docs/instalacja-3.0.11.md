# Sunhill NVR 3.0.11 - nagrywanie, indeksacja i retencja historii

**Kandydat do odbioru, nie wydanie produkcyjnie zweryfikowane.** Baza: 3.0.10, commit `9bbd67b490403cb2fe1a1b1a5c124fc30bd1b233`. Zachowano rewizję schematu 1 (48 tabel), API, konfigurację, HA, backupy, długość segmentów oraz priorytetową rotację z 3.0.10. Panel monitoringu odłożony bez terminu; nie zmieniono współbieżności backupu i eksportu (3.0.12).

## Nagrywanie

- `recording_quality.py`, `supervisor.py`: dla zamkniętego, świeżo zapisanego segmentu **bieżącej sesji** z offsetem UTC wykrywamy duże przekroczenie czasu kontenera względem czasu ściennego (różnica ponad większą z 30 s i 25% czasu ściennego). Mtime jest niezależnym ograniczeniem czasu, nie dowodem rzeczywistej długości wideo. Stary staging i niejednoznaczne nazwy nie wywołują tej reakcji. Plik jest publikowany bez przepisywania zawartości. Pierwsze przekroczenie daje ostrzeżenie; po dwóch kolejnych nieprawidłowych publikacjach tej samej sesji następuje restart wyłącznie danej kamery, z dotychczasowym backoffem. Zdrowy segment zeruje licznik. Watchdog braku zdrowego segmentu nadal działa niezależnie. Dla tej kamery kolejna sesja próbuje `-fflags +genpts`; jeżeli inspekcja wskazuje także istotnie wydłużoną ścieżkę audio przy prawdopodobnej długości wideo, próbuje istniejącej strategii AAC. Nie stosuje wymuszenia wallclock PTS do wszystkich kamer, nie transkoduje wideo. Opcja genpts może uzupełnić brakujące PTS, nie gwarantuje naprawy skoku istniejących PTS/DTS. Nie potwierdzono poprawy na kamerze .31; wymaga próbki wadliwego pliku oraz testu strumienia. Oryginały są zachowane do zwykłej rotacji zgodnie z ochroną, nie mają specjalnej bezterminowej retencji.
- Odseparowano nieoczekiwany wyjątek sondy kodeka jednej kamery; istniejący mechanizm reconnect RTSP, I/O timeout, watchdog, stop/kill i niezależny recorder control pozostają. Brak zmian w domyślnych flagach zdrowych kamer.
- `health_service.py`: ocena ostatniego nagrania native używa wiarygodnego ograniczenia czasu ściennego przy przeszacowanym czasie MP4. Rzeczywista przyszła data oraz niejednoznaczna historia legacy nadal diagnozowane według poprzednich reguł. Nie zmieniono progu alarmu ani formatu HA.

## Indeksacja

- Zdarzeniowe hinty Deferred Index i trwałe checkpointy z 3.0.9/10 bez zmian. Częste skany co 300 s obejmują dzisiaj i jutro (granice dat), co 1800 s także dwa poprzednie dni. Nieudany szerszy skan nie przesuwa terminu kolejnego. Zewnętrzny import do starszych dni może pojawić się później. Pełne uzgadnianie co 6 h i natychmiast po uruchomieniu, odroczone jednostki nadal ponawiane. Nie wydłużono pełnego interwału bez danych o kompletności indeksu. Zachowano istniejące fizyczne sprawdzanie nieobecnych wpisów pod blokadą i FK CASCADE. Nowy weryfikator porównuje konkretne ścieżki i tożsamość w partiach 64; od strony bazy sprawdza fizyczną obecność/bezpieczną ścieżkę. Nie usuwa rekordów, nie blokuje globalnie archiwum. Raport nie jest atomowym snapshotem: aktywna rotacja, nowa publikacja, pliki młodsze niż 30 s oraz niestandardowe układy mogą wpływać na wynik. Powtórzyć na kopii lub stabilnym zakresie dat. Nie utożsamiać równej liczby plików z kompletnością.
- `recording_gaps.py`: raport zakresów niepokrytych przez indeks z uwzględnieniem rzeczywistej długości doby DST, nakładania segmentów i możliwych dwóch momentów czasu w formacie legacy. Pokrycie indeksu nie dowodzi fizycznej ciągłości; niepełna indeksacja, wyłączona kamera, rotacja i aktualnie zapisywany plik mogą tworzyć pozorne luki. Nie generuje nowych alarmów HA za luki historyczne.

## Retencja

- Nowe opcjonalne polityki wieku `audit`, `rotation`, `failed-export`, domyślnie wszystkie 0 (wyłączone). Konfiguracja w MariaDB przez konsolę, bez zmian DDL. Jedna strona 128 rekordów per włączona polityka na cykl health, trwały cursor i godzinna przerwa po pełnym przejściu. Ostateczne warunki wieku, statusu i dzierżawy sprawdzane transakcyjnie. Dla eksportów usuwane tylko zadania `failed` bez result_name, worker i lease_until. Nie usuwa plików eksportu ani poprawnych eksportów. Nie zmieniono istniejącego limitu 10 000 rekordów historii rotacji. Przed włączeniem polityki audytu zapewnić kopię historii i ustalić własne wymagania.
- Nie usuwamy `backup_jobs`/`backup_segments`/manifestów, ponieważ zapewniają identyfikację incydentów, deduplikację i idempotencję; dalsza retencja wymaga odrębnego kontraktu zachowania identyfikatorów. Retencja AI nadal związana z pokryciem nagrań, ze starymi zabezpieczeniami HA i otwartych zdarzeń oraz trwałymi intentami; nie zmieniono formatu metadanych, próbkowania ani automatycznego limitu wieku. Audyt wszystkich tabel i plany SQL z poprzednich wersji uzupełnione o diagnostykę osieroconych tożsamości/strumieni i konfiguracji historii. Dokładne COUNT zapytania diagnostyczne mogą być kosztowne - uruchamiać ręcznie, nie w pętli. InnoDB może zachować przydzielony rozmiar nawet po DELETE; bez automatycznego OPTIMIZE TABLE.

## Wyniki lokalne

553 testy zaliczone, 94 pominięte, 194 podtesty zaliczone (52,09 s). JavaScript 4/4, kompilacja Python i składnia Bash poprawne. Trzy nowe obowiązkowe scenariusze rzeczywistego MariaDB pozostają nieuruchomione (brak serwera i konektora). Próbka rzeczywistego FFmpeg zaliczona, nie jest dowodem skuteczności naprawy kamery .31.

## Odbiór i aktualizacja

Na osobnej VM Ubuntu z MariaDB, konektorem Python, FFmpeg i bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.11.sha256
tar -xzf sunhill-nvr-3.0.11.tar.gz
cd sunhill-nvr-3.0.11
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Obowiązkowe dodatkowe scenariusze rzeczywistego InnoDB: retencja i wznowienie checkpointu, weryfikacja fizycznych ścieżek/tożsamości, detekcja stale pomimo wadliwej długości MP4. Nie uruchamiać runnera na produkcji. Wymagany odbiór CI Ubuntu (verify, install-smoke, default-install), testy 11 kamer, równoległej rotacji, indeksacji, rzeczywistego wadliwego RTSP i HA. Po pozytywnym odbiorze i kopii bazy/konfiguracji standardowa aktualizacja z kompatybilnego 3.x, bez reinstalacji i migracji DDL:

```bash
bash install.sh --update
```

## Diagnostyka po aktualizacji

Użyj konta z dostępem do konfiguracji i odczytu poświadczeń aplikacji, np. `sudo -u sunhill` zgodnie z uprawnieniami instalacji. `PYTHONPATH` wskazuje aktywny katalog aplikacji:

```bash
readlink -f /opt/sunhill-nvr/current
journalctl -u sunhill-recorder.service -u sunhill-index.service -u sunhill-retention.service --since '30 minutes ago' --no-pager | tail -n 150
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.index_verify --camera cam-192-168-1-31 --date 2026-12-03
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.recording_gaps --date 2026-12-03 --camera cam-192-168-1-31 --min-gap 5
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.archive_time --date 2026-12-03 --camera cam-192-168-1-31 --packet-probe --limit 3
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.history_retention
mariadb sunhill_nvr < scripts/database_audit.sql
```

`--packet-probe`: początkowa próbka do 2048 pakietów, nie pełna kontrola całego pliku. Zlicza brakujące znaczniki, DTS wsteczny i skoki między DTS per stream; nie uznaje normalnej zmiany kolejności PTS klatek B za błąd. Odczyt po przypiętym deskryptorze i współdzielonym flock pliku, bez globalnej blokady, kontrola tożsamości po odczycie. `--repair-index` nadal tylko jawnie poprawia potwierdzoną długość w bazie, bez zapisu MP4. Nie wdrożono automatycznej naprawy/remux historycznych MP4 - potrzebna reprezentatywna próbka, prawdziwa weryfikacja odtwarzania i osobny odbiór. Nie podmieniaj oryginałów na podstawie samego mtime.

Polityki wieku (przykładowe, niezalecane jako automatyczne domyślne wartości):

```bash
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.history_retention --set audit 365 --confirm
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.history_retention --set failed-export 90 --confirm
PYTHONPATH=/opt/sunhill-nvr/current/app /usr/bin/python3 -m sunhill_nvr.history_retention --set audit 0 --confirm
```

`0` wyłącza przyszłe usuwanie, nie przywraca historii. Polecenia ustawień nie kasują danych od razu; włączone polityki realizuje health worker. Nie włączać bez własnej decyzji i kopii. Nie kasować trwałych intentów, checkpointów indeksacji ani hintów.
