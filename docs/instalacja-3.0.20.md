# Sunhill NVR 3.0.20 - naprawa aktualizacji i recovery

Kandydat na wydanie. Bez zmiany schematu MariaDB, recordera, indeksatora, rotacji, backupu, eksportu, HA ani zakresu healthcheck. Baza 3.0.19 (80a2f81bb0c684b9a05628e06c1ac15f33d41786). SHA-256 paczki bazowej poprawne.

## Aktualizacja z 3.0.16 i przypiętego recovery 3.0.1

Po odbiorze na izolowanej VM, standardowa aktualizacja z rozpakowanej paczki jako root:

```bash
sha256sum -c sunhill-nvr-3.0.20.sha256
tar -xzf sunhill-nvr-3.0.20.tar.gz
cd sunhill-nvr-3.0.20
bash install.sh --update
```

Nie używać `--repair`, ręcznej wymiany plików recovery, usuwania blokad ani obchodzenia kontroli zdrowia. Dotychczasowy instalator celowo pozostawiał przypięte recovery. Nowy CLI tworzy prywatny snapshot root-approved archiwum, sprawdza jego manifest dotychczasowym weryfikatorem, importuje menedżer z osobnej zweryfikowanej kopii, wstrzymuje jedynie timer aktualizacji i wymaga nieaktywności jego usług. Pod blokadą manager.lock oraz upgrade.lock w fazie migracji wymienia całe drzewo recovery przez Linux renameat2 EXCHANGE, zachowując poprzednią kopię `recovery-previous-*`. Cztery chronione jednostki muszą być identyczne; w przeciwnym razie bezpieczna odmowa i osobna migracja offline. Dopiero następnie zwykła transakcja aktualizacji (backup, fence, restart, health, commit lub rollback). Nie automatyzujemy migracji historycznych jednostek, aktualizacji przez legacy inbox ani pakietów bez nowego modułu. Przy nieudanej aktywacji wersja aplikacji i baza podlegają dotychczasowemu rollbackowi, a zgodny nowszy manager pozostaje celowo przypięty; poprzednie drzewo zachowane. Timer przywracany przy zwykłym powodzeniu/błędzie; SIGKILL procesu CLI może pozostawić timer zatrzymany do ponownego startu lub rebootu (nie wyłączamy autostartu). Nie wznawiać ręcznie, jeżeli trwa inna aktualizacja.

## Weryfikacja

```bash
readlink -f /opt/sunhill-nvr/current
PYTHONPATH=/opt/sunhill-nvr/recovery/app /usr/bin/python3 -c 'from sunhill_nvr import __version__; print(__version__)'
bash healthcheck.sh
```

Po sukcesie oba numery 3.0.20. Healthcheck pozostaje bez argumentów. Raporty każdej fazy health aktualizacji (w tym nieudanej przed rollbackiem) znajdują się w `/opt/sunhill-nvr/control/upgrade/health-<wersja>-<id>.json`, mode 0600. Raport zawiera próby i wyniki poszczególnych jednostek, go2rtc oraz Web i Media API, bez treści odpowiedzi, konfiguracji i sekretów. Raport kandydata i raport przywróconej wersji mają odrębne nazwy. W razie niepowodzenia nie ponawiać w ciemno; przesłać ścieżkę raportu podaną przez instalator. 

## Zmiany

- Gunicorn: wyłączenie nieużywanego Control Socket tylko gdy dostępne w KNOWN_SETTINGS (25.1+); bez zmiany ochrony systemd. To naprawa potwierdzonego błędu socketu, nie dowód jedynej przyczyny rollbacku 3.0.18.
- Timer przy zajętej blokadzie kończy się poprawnie; operacja ręczna zwraca jawny błąd. Brak usuwania blokad.
- Kontrola gotowości do 180 s w ręcznej transakcji, krótsze timeouty poszczególnych prób i JSON zamiast porównania bajtowego; każdy wymagany warunek zachowany. Osobna jednostka boot-finalize zachowuje historyczny kontrakt i systemd timeout/retry.
- Nie zmieniono recovery unit contract. Jeżeli istnieje niedokończona transakcja lub jednostki są inne, aktualizacja odmawia zamiast nadpisywać recovery.

## Odbiór

Test bezpośredni wykorzystuje historyczne drzewa 3.0.16 i recovery 3.0.1, weryfikator 3.0.1, prawdziwe generowanie jednostek, nowy proces menedżera, atomowy exchange oraz transakcję plikową. Symulowane są systemd, nginx, HTTP i baza. Sprawdzono sukces i wymuszony rollback, zachowanie konfiguracji i nagrania testowego. Po zatrzymaniu timera CLI czeka do 30 s na zakończenie trwającej jednostki, resetuje wyłącznie stan failed, nie przerywa aktywnej aktualizacji. Nie ma pośredniego wydania. Nie wykonano rzeczywistego odbioru Ubuntu, MariaDB ani Gunicorn.

Regresja lokalna: 611 zaliczonych, 108 pominiętych, 194 podtesty zaliczone (57,40 s); JavaScript 4/4; kompilacja Python i składnia Bash poprawne; macierz 80/80 zgodna, statusy bez zmian.

