# Sunhill NVR 3.0.1 - czysta instalacja MariaDB

Status: kandydat, jeszcze bez rzeczywistego odbioru Ubuntu/InnoDB dla tego commita. Poprzedni 2.1.0 zaliczył CI, ale nie jest to dowód odbioru zmienionego instalatora 3.0.1.

## Zmiany 3.0.1

Naprawiono wyścig konfiguracji HA i powiadomień backupu, obsługę utraty połączenia przy tworzeniu kursora i import generatora RTSP w teście instalacyjnym. Lokalnie 462 testy i 184 podtesty zaliczone, 85 pominiętych, 4 JS zaliczone. Brak rzeczywistego odbioru MariaDB i Ubuntu 3.0.1. Testy SFTP z Paramiko oraz testy natywnego zapisu nie zostały uruchomione. Paczka wyłącznie kandydacka.

Pełny odbiór na jednorazowej VM z MariaDB, bez działających usług Sunhill:

```bash
sudo apt-get install mariadb-server python3-mariadb-connector python3-cryptography python3-paramiko ffmpeg
sudo systemctl start mariadb
sudo /usr/bin/python3 scripts/mariadb_acceptance.py --confirm-isolated-vm
```

Runner tworzy wyłącznie losowe schematy testowe i konto DML. Nie używać na docelowym serwerze. W GitHub Actions należy uruchomić również pełne zadania instalacyjne i regresję Ubuntu. Aktualizacje 3.x zachowują dane przy zgodnej rewizji schematu; nowe rewizje będą wymagać osobnej jawnej implementacji.

## Kontrakt wersji

- Wyłącznie lokalna MariaDB/InnoDB, 48 tabel, rewizja schematu 1. Instalator tworzy pustą bazę `sunhill_nvr` i oddzielne konto `sunhill_nvr@localhost` (SELECT/INSERT/UPDATE/DELETE), generuje losowe hasło w pliku root:sunhill 0640. Danych starej bazy nie odczytuje. Nie używa pliku pośredniego ani fallbacku. Ścieżka `database` w konfiguracji jest prywatną przestrzenią nazw dla stanu i blokad, nie plikiem bazy.
- Katalogi MP4 i format nagrań pozostają bez zmian. Identyczne slugi kamer są potrzebne do przypisania starego archiwum. Własne identyfikatory rekordów, konta, uprawnienia, konfigurację HA, token backupu i historyczne metadane trzeba utworzyć od nowa. Ochrony nagrań i historii backupu nie odzyska sam skan MP4.
- Brak aktualizacji 2.x do 3.0.1. Aktualizacja i rollback w obrębie natywnej instalacji pozostają, z logicznymi kopiami `.innodb.gz` i kontrolą rewizji schematu. Konserwacja WWW pozostaje niedostępna.

## Czysta VM

Na osobnej VM Ubuntu Server 26.04, po sprawdzeniu paczki SHA-256:

```bash
tar -xzf sunhill-nvr-3.0.1.tar.gz
cd sunhill-nvr-3.0.1
sudo bash install.sh --check nvr.local
sudo bash install.sh nvr.local
```

Instalator sam instaluje i uruchamia MariaDB. Bez flag migracji i bez ręcznego tworzenia bazy/konta. Jeżeli podajesz drugi argument `/home/store`, dysk musi już być zamontowany; instalator używa katalogów `kamery`, `.sunhill-staging`, `.sunhill-exports`. Jeśli wstępna instalacja nie powiedzie się po utworzeniu bazy lub konta, instalator odmawia ich ponownego użycia; zachowaj diagnostykę, najlepiej odtwórz pustą VM. Nie usuwaj istniejącej bazy automatycznie.

## Istniejące nagrania

Najpierw odbierz instalację na pustym magazynie lub kopii dysku, nie na jedynym archiwum produkcyjnym. Zapisz konfiguracje kamer i ich slugi, uprawnienia UID/GID katalogów oraz niezbędne chronione MP4. Wyłącz starą VM przed odłączeniem dysku; nigdy nie montuj tego samego ext4 do zapisu w dwóch VM. Nie formatuj dysku, nie zmieniaj masowo właściciela plików. Upewnij się, że nowe konto sunhill ma dostęp do istniejących danych, w razie potrzeby użyj istniejącej grupy magazynu (`SUNHILL_STORAGE_GROUP`). Zapewnij zapas miejsca powyżej progów retencji przed podłączeniem. Jeśli rotacja mogłaby ruszyć, pozostań na kopii do czasu odbioru i zweryfikowania ochrony nagrań.

Po instalacji zarejestruj administratora kodem jednorazowym, dodaj kamery z dokładnie tymi samymi slugami i skonfiguruj HA. Uruchom pełne indeksowanie z panelu. Porównaj liczby i odtwórz próbki starych i nowych nagrań. Zweryfikuj ciągłość wszystkich kamer, eksport i backup. Nie usuwaj starej VM do zakończenia odbioru.

## Kontrole

```bash
systemctl status mariadb.service sunhill-recorder.service sunhill-index.service --no-pager
sudo mariadb -e 'SELECT COUNT(*) AS tables_innodb FROM information_schema.TABLES WHERE TABLE_SCHEMA="sunhill_nvr" AND ENGINE="InnoDB"; SELECT * FROM sunhill_nvr.schema_revision; SELECT COUNT(*) AS recordings FROM sunhill_nvr.recordings;'
```

Oczekiwana liczba tabel: 48, rewizja: 1. Liczba nagrań rośnie w miarę indeksowania.

## Odbiór wersji

CI ma uruchamiać wyłącznie natywny scenariusz MariaDB oraz standardowe instalacje i regresję. Testy konwersji 3/10/50 GiB zostały usunięte z bieżącego CI. `tests/legacy_2x/` zachowuje nieprzeniesione przypadki regresji wykorzystujące poprzedni backend; nie są liczone jako zaliczone. Odbiór instalacji i prawdziwego InnoDB jest nadal wymagany.
