# Sunhill NVR 3.0.18 - jeden healthcheck.sh

Kandydat na bazie 3.0.17 (`a86aa193a22bc6a47f57f87c0969de8a5dc5f9ab`). Poprawka sposobu uruchamiania audytu, bez zmian działania usług, schematu MariaDB, mechanizmów nagrywania, indeksacji, backupów i rotacji. Numer wydania zwiększony, aby nie nadpisywać istniejącej paczki 3.0.17.

## Diagnostyka

Z głównego katalogu rozpakowanej paczki, jako root:

```bash
bash healthcheck.sh
```

Bez żadnych argumentów. Uruchamia wszystkie osiem sekcji audytu, w tym pełną kontrolę JSON historii AI, rozmiar bazy i wszystkich 48 tabel, fizyczne zajęcie dysku, bieżące RTSP i ostatni MP4 każdej kamery, pełną kontrolę indeksu względem archiwum, usługi, logi, rotację, retencję, kolejki, HA, backup i eksport. Domyślne okno logów 24 h; limity czasu sekcji 900 s, archiwum 3600 s. Szczegóły i polecenia do dalszej diagnostyki pojawiają się automatycznie przy problemach. Zachowano wszystkie kontrole z 3.0.17 oraz możliwość korzystania z wewnętrznego modułu przez polecenia pogłębione drukowane w raporcie. Skrypt nie przyjmuje argumentów. Stary `scripts/healthcheck.sh` uruchamia ten sam pełny audyt.

Skrypt preferuje moduł z własnej kompletnej paczki, aby nie użyć przypadkiem starszego kodu audytora. Jeżeli skopiowano sam skrypt do innego katalogu, używa modułu z `/opt/sunhill-nvr/current/app` (wymaga zainstalowanej 3.0.17 lub nowszej z tym modułem). Można go uruchomić z rozpakowanej paczki również przed aktualizacją na zgodnej instalacji 3.x, ale różnica wersji zostanie zgłoszona.

Statusy OK/WARN/FAIL/UNKNOWN/SKIP oraz kod zakończenia 0/1/2 zachowane. Brak uprawnień, przekroczony limit czasu lub niepełny skan nie stanowią dowodu poprawności. Skrypt pozostaje read-only, nie restartuje usług i nie wysyła testowych powiadomień ani plików do zdalnego backupu. Nie dekoduje wszystkich historycznych plików MP4. Weryfikacja podczas pracy usług nie jest atomowym snapshotem. Pełny zakres i ograniczenia istniejących kontroli: `docs/instalacja-3.0.17.md` (opis historyczny). Rzeczywisty odbiór MariaDB/Ubuntu pozostaje otwarty.

## Aktualizacja po pozytywnym odbiorze integracyjnym

```bash
sha256sum -c sunhill-nvr-3.0.18.sha256
tar -xzf sunhill-nvr-3.0.18.tar.gz
cd sunhill-nvr-3.0.18
bash install.sh --update
```

Nie publikowano na GitHub. Bez reinstalacji i migracji schematu.

## Wyniki lokalne

602 testy zaliczone, 108 pominiętych, 194 podtesty zaliczone (51,61 s), JavaScript 4/4. Cztery nowe testy skryptu zaliczone. Odbiór rzeczywistego MariaDB i Ubuntu nie był wykonywany w tej rewizji.
