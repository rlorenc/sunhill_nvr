# Sunhill NVR 3.0.13 - rezerwacje eksportu i koordynacja procesów

Kandydat do odbioru, nie wydanie produkcyjnie zweryfikowane. Baza: 3.0.12 (`17a90a91033855f70824419128db286333e002b4`), SHA-256 i zgodność śledzonych plików z paczką zweryfikowane. Użytkownik zaakceptował wykorzystanie numeru 3.0.13 na backend. Panel wydajności nadal odłożony. Zachowano schemat 1 (48 tabel), API, konfigurację, HA, dotychczasowe mechanizmy nagrywania, backupu, retencji, indeksacji oraz standardowy aktualizator. Nie wprowadzono migracji DDL.

## Eksport i ochrona nagrań

`export_reservations.py`: przed kodowaniem, pod współdzieloną blokadą archiwum, zapisywane są trwałe znaczniki źródeł w `system_settings` (`export-source:<sha256 ścieżki>:<id zadania>`, wartość ID). Transakcja domeny export weryfikuje aktywny token, dzierżawę i brak anulowania. Partie zapisu ograniczają wielkość zapytań, nie liczbę źródeł. Blokada całego archiwum jest zwalniana po zatwierdzeniu rezerwacji i przed FFmpeg. Planowanie i transakcja rezerwacji nadal wymagają krótkiej globalnej synchronizacji; czas planowania nie ma twardej gwarancji.

Rotator i czyszczenie starych pustych MP4 sprawdzają rezerwacje razem z dotychczasową ochroną, również po uzyskaniu wyłącznej blokady, przed unlink. Eksport nadal otwiera pliki z kontrolą tożsamości i mount, utrzymuje flock pojedynczego źródła i sprawdza jego niezmienność po kodowaniu. Chwilowy konflikt flock zwraca zadanie do kolejki na aktualnym tokenie. Rezerwacje pozostają przy odroczeniu i restarcie MariaDB. Są nieaktywne dla stanów done/failed lub usuniętego zadania. Sprzątanie do 128 starych znaczników na przebieg, także przy oczekujących eksportach (co 60 s w pętli schedulera). Jeśli nie działa lokalny encoder, przeterminowane dzierżawy są oznaczane jako przerwane według dotychczasowej polityki claim, nawet gdy brak budżetu na eksport. Nie ponawia się automatycznie niepewnego commitu.

Rezerwacje chronią ścieżki, nie przechowują kopii danych. Przed pierwszym zaplanowaniem zakolejkowany eksport nie ma jeszcze znaczników. Nie chronią przed ręcznym usunięciem lub wymianą pliku poza NVR. Po odroczeniu ponowne planowanie zachowuje kontrolę uprawnień i tożsamości. Jeżeli wszystkie kwalifikujące się źródła są zarezerwowane, rotator może nie odzyskać miejsca: nie wprowadzono cichego unieważniania rezerwacji poniżej minimum. Administrator może anulować eksport, a alarm rotacji pozostaje. Przed ewentualnym rollbackiem do starszej wersji zakończyć lub świadomie anulować odroczone eksporty; stary kod nie respektuje nowych znaczników. Nie uruchamiać jednocześnie workerów różnych wersji.

## Rotacja: trend i potok

`rotation_service.py`: status `rotation_last_cycle_3_0_10` pozostaje zgodny wstecznie, zawiera dodatkowo `trend_samples`, `net_free_bps`, `sustained_depletion`, `seconds_to_emergency`. Do 33 próbek z ostatnich 600 sekund, co najmniej 4 pomiary i 120 sekund dla wykrycia trwałego spadku poniżej minimum, porównanie obu części okna. Zmiana progów resetuje okno; nieaktualne i niemonotoniczne próbki są odrzucane. Spadek trwały eskaluje do rotation_blocked także przy dodatnim bilansie pojedynczych cykli. Szacowane tempo netto obejmuje wszystkie procesy korzystające z tego samego wolumenu, nie jest pomiarem bitrate kamer ani przepustowości usuwania. Szacunek czasu do progu awaryjnego zakłada utrzymanie obecnego trendu i nie jest gwarancją. Wykryty trwały spadek zwiększa zapas celu bieżącej rotacji, ograniczony do skonfigurowanego minimum+bufora. Końcowy statvfs po zatrzymaniu spekulacyjnych sond; nie raportować wyniku sprzed długiego skanowania. Dotychczasowy próg recordera i brak limitu liczby plików zachowane.

`retention.py`, `priority_index.py`, `workers.py`: pierwszy blok do 16 kandydatów nadal przygotowywany synchronicznie. Jeden dodatkowy blok może być sondowany przez niezależny wątek z własnym połączeniem (odczyt indeksu i weryfikacja mount), do dwóch sond FFprobe. Zatwierdzanie przygotowanego bloku odbywa się w głównym wątku rotatora po ponownym otwarciu i kontroli tożsamości, bez współbieżnego nabywania globalnego flock przez własny worker. Po osiągnięciu celu spekulacyjne sondy są zatrzymywane między operacjami, dołączane przed końcowym statvfs. Trwający FFprobe nadal może czekać do 10 s, a pierwsza partia w najgorszym przypadku dłużej; 15 s to interwał kolejnych cykli, nie gwarantowany czas ich wykonania. Nie zmieniono kolejności chronologicznej, ochrony, kontroli aktywności, trwałych intentów ani bezpieczeństwa awaryjnego. Nie jest to jeszcze niezależny stale działający potok między cyklami.

## Wspólny budżet backupu i eksportu

`auxiliary_slots.py`: 4 sloty techniczne w lokalnym katalogu stanu, wspólne dla usług, z krótkim flock przy przydziale i blokadami utrzymywanymi przez czas partii/zadania. Limit wyliczany z dotychczasowych dynamicznych budżetów (minimum/bufor, CPU/RAM/PSI). Slot 0 przeznaczony dla backupu. Przy niskiej presji i odpowiednich zasobach łączny limit 4, przy umiarkowanej 2, silnej 1; na jednym CPU dopuszczenie eksportu pozwala na 2 sloty jak dotąd. Gdy budżet zmaleje podczas aktywnego zadania, nie wywłaszcza się transferów tylko z powodu obciążenia; backup zachowuje jeden slot, jeśli dostępny. Sloty są zwalniane przy zakończeniu procesu (flock), bez trwałych dzierżaw. Jest to limit dopuszczania operacji, nie globalny limit wątków CPU ani B/s; działa dla współpracujących usług w tym samym katalogu stanu. Dotychczasowe priorytety systemd, dwa eksporty, 1-4 transfery backupu i presja miejsca pozostają.

`backup.discover`: odrzuca w SQL źródła już załączone do danego zadania (`NOT EXISTS`), zamiast pobierać wszystkie wpisy do Pythona i odfiltrowywać już przesłane. Dotychczasowa kolejność i deduplikacja są zachowane. Nadal następuje wyszukiwanie brakujących segmentów przy kolejnej partii; nie wprowadzono trwałego planu kolejki ani współdzielenia/reuse sesji FTP/SFTP. Nie zmieniono bezpieczeństwa protokołów. Globalne domeny transakcyjne MariaDB pozostają dla spójności. Nie rozluźniono warunku pełnego pokrycia indeksu przed kasowaniem metadanych AI: niekompletny indeks nie dowodzi braku nagrania. Dalsza niezależność retencji metadanych wymaga dowodu kompletności zakresu fizycznego; kolejka intentów pozostaje trwała. Nie uznawać tych punktów za zakończone.

## Wyniki lokalne

569 zaliczonych, 97 pominiętych, 194 podtesty zaliczone (68,89 s); JavaScript 4/4. Testy celowane: 79 zaliczonych, 10 podtestów. Kompilacja Python i składnia Bash poprawne. Brak lokalnego serwera MariaDB i konektora Python; scenariusz natywny nieuruchomiony. Brak odbioru Ubuntu oraz pomiarów produkcyjnych.

## Odbiór i aktualizacja

Na osobnej VM Ubuntu z MariaDB, konektorem Python, FFmpeg i bez uruchomionego NVR:

```bash
sha256sum -c sunhill-nvr-3.0.13.sha256
tar -xzf sunhill-nvr-3.0.13.tar.gz
cd sunhill-nvr-3.0.13
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Dodatkowy obowiązkowy scenariusz InnoDB: zapis rezerwacji, odroczenie, ponowne połączenie, rozdzielenie ochrony ścieżek, anulowanie, usunięcie starych znaczników i odrzucenie starego tokena. Nie uruchamiać runnera na produkcji. Pozytywny odbiór wymaga dodatkowo CI Ubuntu (verify, install-smoke, default-install) oraz długotrwałego testu kopii archiwum z 11 kamerami, pełną indeksacją, backupem i dwoma eksportami podczas rotacji. Przed aktualizacją kopia bazy i konfiguracji, weryfikacja miejsca. Po odbiorze standardowa aktualizacja z kompatybilnego 3.x:

```bash
bash install.sh --update
```

## Diagnostyka po aktualizacji

```bash
readlink -f /opt/sunhill-nvr/current
mariadb sunhill_nvr -e "SELECT JSON_PRETTY(value) FROM system_settings WHERE \`key\`='rotation_last_cycle_3_0_10';"
mariadb sunhill_nvr -e "SELECT j.id,j.status,COUNT(*) AS reserved_paths FROM system_settings s JOIN export_jobs j ON j.id=CAST(s.value AS UNSIGNED) WHERE s.\`key\` LIKE 'export-source:%' AND j.status IN ('queued','running') GROUP BY j.id,j.status;"
journalctl -u sunhill-retention.service -u sunhill-index.service -u sunhill-export.service -u sunhill-backup.service --since '30 minutes ago' --no-pager
```

Nie usuwać ręcznie znaczników export-source ani plików auxiliary-slot-*.lock podczas pracy usług. Nie podnosić statusów wymagań na podstawie samych testów lokalnych. Brak publikacji zdalnej.
