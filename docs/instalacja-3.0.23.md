# Sunhill NVR 3.0.23 - natywne ramki AI

Kandydat na bazie 3.0.22 (`7dc380439d6d5a9fad1562a33fd3d1e686543726`), SHA-256 i zgodność 393 plików bazowych potwierdzone. Zachowane schema 1 (48 tabel), automatyczne recovery i rollback, nagrywanie, segmentacja, staging, rotacja, indeksacja, retencja, backup, eksport i polityka HA. Brak puli MariaDB, zmiany limitu i częstotliwości zapisu historii AI. Próg zdarzeń 2 s nie dotyczy ramek.

## Aktualizacja

```bash
sha256sum -c sunhill-nvr-3.0.23.sha256
tar -xzf sunhill-nvr-3.0.23.tar.gz
cd sunhill-nvr-3.0.23
bash install.sh --update
```

Bez wersji pośrednich, jeżeli obecna instalacja ma zgodny schemat 3.x. Odbiór na docelowym Ubuntu/InnoDB pozostaje otwarty.

## Przyczyny i zmiany

- Porównanie kodu SQLite 2.0.8 z 3.0.22 potwierdza identyczne parsery transportów Baichuan i ONVIF. Ograniczenie 15 s istniało przed migracją. Nie należy przypisywać samego problemu zmianie protokołów. Migracja wprowadziła natywne transakcje i blokady kamery oraz koszt inicjalizacji sesji MariaDB per próbka. SQLite także otwierała osobne połączenie, lecz nie miała tego samego protokołu i blokad wiersza. Błędy bazodanowe mogły przerywać odbiór metadanych i nie były logowane. Nie ustalono faktycznych powodów rozłączeń wszystkich kamer.
- Jeden właściciel połączenia per wątek transportu, lazily open, reuse w ramach subskrypcji, do dwóch utrzymywanych połączeń metadanych na kamerę (dla 11 kamer do 22), plus krótkie połączenia discovery. To nie jest pula ani współdzielenie połączenia między wątkami. Błąd zapisu nie rozłącza strumienia; kolejna próbka może trafić do świeżego połączenia po 1 s, bez automatycznego replay niepewnego commitu. Zachowane blokady i atomowość. Nadal nie ma gwarancji zapisania każdej próbki w trakcie awarii DB; nie gromadzimy nieograniczonej kolejki.
- Baichuan: początkowe rozpoznanie profilu 30 s; po potwierdzeniu brak nowych AI Mark nie jest sam w sobie awarią. Błąd odczytu/połączenia nadal powoduje odtworzenie subskrypcji. Oba transporty retry 5/10/20/30 s. Logi per kamera, transport i profil, ograniczenie powtórzeń do 60 s; nie ujawniają URL, haseł ani surowych wyjątków. Status DB pozostaje wspólny dla kamery. W przypadku kamer dostarczających metadane tylko przy ruchu brak świeżej próbki nie oznacza awarii; nie wymyślamy pustych obserwacji.
- Historia: maksymalnie 64 najbliższe obserwacje przed i 64 po odtwarzanej pozycji w oknie ±5 s. Złożony indeks `(camera_id,stamp_ms)` już istnieje, bez DDL. Prefetch co 2 s przesunięcia czasu, cache ograniczony, jawne puste próbki i zmiana sesji respektowane. Maksymalna tolerancja wcześniejszej obserwacji 1200 ms, wcześniejszy look-ahead do 600 ms. To przybliżona synchronizacja, a nie deklaracja dokładności klatkowej. Ramki nie są generowane bez danych kamery.
- Live: polling co 500 ms, jedno żądanie naraz, bufor maks. 48 próbek i dotychczasowe dopasowanie do MSE. Krótkie nieudane pobranie nie zeruje od razu bufora; po utracie świeżości ramki są ukrywane. Ograniczenia mobilne bez zmian.

## Odbiór na NVR

Po aktualizacji i kilku minutach działania:

```bash
journalctl -u sunhill-health.service --since '15 minutes ago' --no-pager | grep -F 'Native metadata'
```

```sql
SELECT c.slug,s.state,FROM_UNIXTIME(s.checked_ms/1000) AS checked,
 ROUND((UNIX_TIMESTAMP(NOW(3))*1000-l.received_ms)/1000,2) AS age_s,
 ROUND((l.received_ms-l.stamp_ms)/1000,3) AS delay_s,
 JSON_LENGTH(l.objects_json) AS objects
FROM cameras c LEFT JOIN camera_metadata_status s ON s.camera_id=c.id
LEFT JOIN camera_metadata_latest l ON l.camera_id=c.id
WHERE c.enabled=1 ORDER BY c.slug;
```

`database=... errno=1205/1213` wskazuje na timeout/deadlock zapisu, `phase=preview`/`main`/`metadata-profile` na problem transportu lub profilu. Brak komunikatów nie oznacza gwarancji ciągłości. Sprawdzić również kamery z wcześniej niedostępnymi danymi w ruchu, zarówno live, jak i w archiwum pojedynczym i synchronicznym. Porównać `Max_used_connections` z limitem MariaDB. `bash healthcheck.sh` raportuje wiek obserwacji, różnicę zegara i liczbę obiektów bez wysyłania alarmów HA. Nie zmieniono mobilnych ograniczeń ani danych historycznych.

## Testy

Pięć nowych testów lokalnych: gęsta historia z jawną pustą próbą, reuse i brak replay, symulowana awaria DB bez zerwania subskrypcji, potwierdzony bezczynny Baichuan oraz ograniczone rozpoznanie profilu. Dodatkowe przypadki JS i obowiązkowy natywny scenariusz gęstej historii w runnerze MariaDB. Rzeczywiste kamery, MariaDB i Ubuntu wymagają odbioru.

Końcowa regresja: 637 zaliczonych, 113 pominiętych, 194 podtesty zaliczone, 72,62 s. JavaScript 4/4; kompilacja Python, składnia Bash i macierz 80/80 zgodne (75 K, 5 C). Natywny scenariusz i rzeczywisty odbiór kamer nadal niewykonane.
