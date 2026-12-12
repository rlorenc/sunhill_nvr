# Sunhill NVR 3.0.14 - backup, współbieżność MariaDB i retencja zakresowa

**Niezweryfikowany kandydat do odbioru.** Baza: 3.0.13 (`6eff19b7cc14b9e1d8dc476c7a4336cb26f5cd7f`), SHA-256 i historia Git zweryfikowane. Użytkownik połączył punkty wysokiego i krytycznego priorytetu w jednym wydaniu. Bez panelu monitoringu, bez zmian DDL (48 tabel, rewizja 1), API, konfiguracji, HA, nagrań, segmentów, ochrony i aktualizatora. Nie uruchamiać jednocześnie usług różnych wersji.

## Trwała kolejka backupu

`backup_queue.py` zapisuje w istniejącej tabeli `system_settings` konkretne ścieżki segmentów. Klucz `backup-queue:<id zadania>:<odwrócony czas>:<sha256 ścieżki>` mieści się w 128 znakach, porządkuje nowszy materiał przed starszym. Kolejka nie zawiera danych uwierzytelniających. Zapis partiami 64 przed transferem, znacznik odświeżenia po zakończonym zapisie. Po restarcie i ponownym połączeniu z bazą niepotwierdzone wpisy pozostają. Potwierdzenie dopiero po trwałym wpisie w `backup_files`. Gotowe ścieżki pobierane stronami, z pominięciem już załączonych segmentów i prób odroczonych do przyszłego terminu. Aktualna tożsamość i zakres nagrania ponownie odczytywane z `recordings` i `recording_identity`; kolejka nie stanowi dowodu istnienia ani ochrony pliku. Wstępne historyczne wyszukiwanie i uzgadnianie co 30 s podczas obsługi aktywnego zadania, także po wyczerpaniu gotowych wpisów i przed finalizacją. Nie jest to jeszcze kolejka uzupełniana bezpośrednio przez recorder przy publikacji. Dotychczasowe rezerwacje, deduplikacja, próby, manifesty, odczyt zwrotny i HA zachowane. Usuwanie terminalnych znaczników w osobnych krótkich transakcjach, do czterech stron po 64 na prefiks co 30 s. Nie usuwać ręcznie wpisów z kolejki.

## Sesje FTP, FTPS i SFTP

`backup_transport.SessionPool`: maksymalnie 4 sesje w procesie backupu, wyłączna dzierżawa klienta protokołu, brak współdzielenia klienta przez aktywne wątki. Ponowne użycie pomiędzy transferami i partiami. Klucz zależy od całej konfiguracji celu, łącznie z uwierzytelnieniem, trybem TLS i pinem SSH. Sesje pozostają w pamięci, nie zapisują nowych danych uwierzytelniających na dysku. Wygaszenie bezczynnych po 30 s przy kolejnej obsłudze puli, zamknięcie na koniec usługi. Błąd powoduje odrzucenie sesji; nie powtarza automatycznie operacji o nieznanym wyniku. Ponowienie odbywa się przez dotychczasową trwałą obsługę prób i weryfikację istniejącego obiektu zdalnego. FTP przy każdym pliku wraca do zapamiętanego katalogu startowego lub korzenia dla ścieżki absolutnej. TLS, sprawdzenie klucza hosta SFTP i bezpieczeństwo ścieżek bez zmian. Test loopback rzeczywistego FTP wykazał jedną autoryzację dla dwóch plików oraz nowe połączenie po odrzuceniu sesji. Nowa ścieżka reuse FTPS/SFTP wymaga odbioru na docelowych serwerach; brak paramiko w środowisku testowym.

## Blokady i identyfikatory

`jobs.enqueue`: samodzielny INSERT do tabeli z natywnym AUTO_INCREMENT bez globalnej domeny export. `jobs.reserve_result`: atomowy UPDATE jednego zadania z kontrolą statusu, tokena, dzierżawy i nieprzydzielonego wyniku. `backup.release_claim`: atomowe zwolnienie jednego segmentu po dopasowaniu właściciela i stanu, bez globalnej blokady backupu. `backup.attach_completed`: uzgadnianie istniejących obiektów w partiach 64 z zachowaniem kolejności start/segment_id, ponowne potwierdzenie aktywnego zadania; krótsze transakcje domenowe. Claim eksportu, uprawnienia, rezerwacje, wybór i zatwierdzenie segmentów nadal mają synchronizację wymaganą przez niezmienniki wielu rekordów.

`archive.refresh`: odczyt i aktualizacja trwałego licznika nagrań tylko przy przydzielaniu nowych ID, nie przy skanie aktualizującym istniejące rekordy. `recordings` już ma AUTO_INCREMENT, lecz trwały highwater chroni nieużycie historycznego ID po odtwarzaniu snapshotu, również gdy usunięto najwyższe ID. Kamera ma dodatkowe zależności historyczne (np. eksporty, audyt, layouty). Nie usunięto globalnych liczników ani nie dokonano migracji schematu. Zmiana strategii alokacji, niezależne transakcje archiwum per kamera i szersze usuwanie blokad wymagają rzeczywistej weryfikacji InnoDB oraz kontraktu snapshot/restore; nie są zamknięte. Brak planów zapytań i pomiarów wydajności produkcyjnej.

## Retencja metadanych bez kompletnego globalnego indeksu

`scoped_coverage.py`: gdy globalny indeks nie jest zweryfikowany, rotator może uzgodnić konkretny przedział trwałego intentu usunięcia. Weryfikuje odpowiednie lokalne katalogi dni jednej kamery z zapasem na maksymalną prawidłową długość segmentu 24 h i offset UTC <24 h; obie możliwości DST. Wymaga wyłącznej blokady archiwum na czas dowodu i usuwania metadanych (bez publikacji lub zmian indeksu). Sprawdza mount, ścieżki, urządzenie, inode, rozmiar, mtime i ctime, rozpoznawalny czas oraz istniejący wpis indeksu z odpowiadającą tożsamością. Dowiązania, nierozpoznane MP4, niespójny czas, brak wpisu lub upływ budżetu oznaczają odroczenie. Chroni zdarzenia HA, metadane innych kamer i pokrycie zachowane przez nakładające się segmenty. Nie uznaje samego braku wpisu za brak pliku. Dotychczasowa ścieżka po kompletnym pełnym indeksie bez zmian. Zapis pozycji kolejki zakresowej (`rotation-scoped-cursor-3_0_14`) pozwala przejść do dalszych intentów i wrócić po zawinięciu. Budżet 3 s kontrolowany pomiędzy operacjami, nie jest twardym timeoutem systemu plików ani SQL. Koszt weryfikacji zakresowej oraz czas blokowania publikacji wymagają pomiaru na docelowym archiwum. Nierozpoznawalny lub zbyt kosztowny zakres może pozostać odroczony; nie kasować go ręcznie. Bez zmian limitu wieku i zasad ochrony danych.

## Wyniki i blokery

Pełna regresja lokalna: 575 zaliczonych, 100 pominiętych, 194 podtesty zaliczone (70,51 s); JS 4/4; kompilacja Python i składnia Bash poprawne. Testy `tests/test_backend_314.py` obejmują rzeczywisty FTP, rozłączne dzierżawy, wygaśnięcie sesji, trwałe potwierdzenie kolejki (model SQL), kontrolę plików i granic czasu. Trzy dodatkowe obowiązkowe scenariusze native w `tests/test_mariadb_backend_314.py`: kolejka i ponowne połączenie, bezpieczna retencja zakresowa, niezależne operacje export. **Nie wykonano ich na rzeczywistym MariaDB.** Próba apt update nie powiodła się z powodu DNS (deb.debian.org); brak mariadbd i konektora Python. Uruchomienie runnera zatrzymane przez bramkę izolowanej VM (systemctl list-units zwraca 1, brak działającego systemd). Brak rzeczywistego Ubuntu, ProFTPD/SFTP i odbioru produkcyjnego. Nie podnoszono statusów 80 pozycji. Wszystkie pominięte scenariusze pozostają otwarte.

## Odbiór i aktualizacja

Na osobnej VM Ubuntu z MariaDB, konektorem Python, FFmpeg i bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.14.sha256
tar -xzf sunhill-nvr-3.0.14.tar.gz
cd sunhill-nvr-3.0.14
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner wykorzystuje losowe schematy testowe i konto DML. Nie uruchamiać na produkcji. Wymagany rzeczywisty CI Ubuntu (verify, install-smoke, default-install), testy FTP/FTPS/SFTP na docelowych serwerach, scenariusz restartu podczas transferu i odtwarzania snapshotu, długotrwały test równoległego nagrywania/rotacji/backupów/eksportów na kopii archiwum. Przed aktualizacją zabezpieczyć kopię bazy i konfiguracji. Dopiero po pozytywnym odbiorze:

```bash
bash install.sh --update
```

## Diagnostyka po aktualizacji

```bash
readlink -f /opt/sunhill-nvr/current
mariadb sunhill_nvr -e "SELECT SUBSTRING(\`key\`,14,32) AS job_id,COUNT(*) AS queued FROM system_settings WHERE \`key\` LIKE 'backup-queue:%' GROUP BY job_id;"
mariadb sunhill_nvr -e "SELECT COUNT(*) AS pending_metadata FROM system_settings WHERE \`key\` LIKE 'rotation-metadata:%';"
mariadb sunhill_nvr -e "SELECT value FROM system_settings WHERE \`key\`='rotation-scoped-cursor-3_0_14';"
journalctl -u sunhill-backup.service -u sunhill-retention.service -u sunhill-index.service --since '30 minutes ago' --no-pager
```

Kolejka zawiera wskazówki, nie liczbę pewnych braków w backupie; ukończone lub opóźnione wpisy mogą jeszcze być obecne. Porównywać stan `backup_jobs`, `backup_attempts`, `backup_files` i manifesty, nie wnioskować o integralności z samego licznika. Rollback do 3.0.13 ignoruje nowe wskazówki i ponownie wyszukuje brakujące segmenty. Oryginalny mechanizm rollbacku i rezerwacje eksportu pozostają; przed przejściem niżej niż 3.0.13 uwzględnić instrukcję tamtego wydania. Nie publikowano na GitHub.
