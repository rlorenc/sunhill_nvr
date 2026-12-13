# Sunhill NVR 3.0.22 - zdarzenia archiwalne i kwalifikacja AI

Kandydat na bazie 3.0.21, commit bazowy `69a29d7bfd00077dc71dd16e4b979e679715ca4f`. SHA-256 i zgodność 387 śledzonych plików paczki bazowej z HEAD potwierdzone. Bez zmiany schematu MariaDB (rewizja 1, 48 tabel), konfiguracji serwera, timeoutów, retencji, nagrywania, FFmpeg, stagingu, indeksacji, backupu, eksportu, rotacji i polityki HA z 3.0.21. Żadnego automatycznego kasowania starych zdarzeń.

## Aktualizacja

```bash
sha256sum -c sunhill-nvr-3.0.22.sha256
tar -xzf sunhill-nvr-3.0.22.tar.gz
cd sunhill-nvr-3.0.22
bash install.sh --update
```

Zachowano automatyczne odświeżanie recovery, kopię danych i rollback. Nie potrzeba reinstalacji, ręcznego DDL ani wersji pośredniej przy zgodnym schemacie 3.x. Odbiór docelowej instalacji pozostaje otwarty. W przypadku nieudanej aktualizacji zachować raport `health-3.0.22-*.json`.

## Co się zmieniło

- Nowe znaczniki `camera-object` powstają dopiero po minimum 2000 ms obserwacji tej samej tożsamości (lub klasy w przypadku źródła bez ID śledzenia). Przerwa do 2000 ms pomiędzy obserwacjami może kontynuować epizod. Koniec to ostatnia rzeczywista obserwacja, a nie sztucznie dodane dwie sekundy. Stan jest zapisywany w jednej pozycji `system_settings` na kamerę, pod dotychczasową blokadą kamery, razem z metadanymi. Uwzględniana jest także poprzednia zaakceptowana obserwacja nieujęta w historii 1 Hz.
- ONVIF: odrębne śledzenie natywnego ID w obrębie sesji transportu, bez sztucznego dopasowania pomiędzy kamerami lub sesjami. Fuzja zachowuje tożsamość tego samego transportu, gdy dołącza/odłącza się drugi. Baichuan: brak stabilnych ID obiektów, więc kwalifikujemy obecność klasy, nie identyfikujemy indywidualnych osób. Zachowano unikalność `(camera_id,started_at,event_type,source)` - dwa obiekty tej samej klasy rozpoczynające się w tej samej sekundzie kwalifikują się niezależnie, lecz dzielą jeden znacznik klasy. Bez migracji i bez wymyślania czasu.
- Historia surowych obserwacji, prostokąty AI, pozycje i natywne alarmy Reolink/ONVIF, `camera-plate` i HA pozostają bez zmian. Pojedyncza krótka detekcja pozostaje widoczna w metadanych obrazu; nie tworzy nowego znacznika klasy. Tablice i natywne alarmy punktowe nadal mogą mieć zerową długość. Stare znaczniki, w tym zerowe, nie są przepisywane ani usuwane.
- Obydwa endpointy odczytu zdarzeń korzystają z `event_read.py`: indeksowane zapytania zakresowe do wąskich rekordów, liniowy algorytm maksimów poprzedzających w Pythonie, bez CTE okienkowych w ścieżce WWW. Paginacja rosnąca przenosi zagregowane pokrycie wcześniejszych rekordów i nie odczytuje ponownie ich payloadów. Malejąca nie czyta późniejszych początków. Nadal przelicza pokrycie wcześniejszych rekordów; nie wprowadzono współdzielonego cache. Pełne dane (box, zone, nazwa) tylko dla wynikowej strony, partiami 512 ID; spójna migawka MVCC. Zachowano dotychczasową deduplikację pełnego pokrycia, priorytet źródeł, otwarte i zamknięte przedziały, ACL, filtry, kursory i DST.
- UI: zdarzenia pojawiają się w miarę pobierania stron, status wskazuje częściowy odczyt. Lista ma po 200 pozycji z nawigacją, wszystkie odczytane zdarzenia pozostają dostępne. Oś czasu grupuje wizualnie tylko znaczniki tej samej klasy zajmujące ten sam piksel, bez modyfikowania danych. Mobilne ograniczenia analityki bez zmian.

## Pomiar lokalny

`python3 scripts/event_read_benchmark.py` na danych syntetycznych. Algorytm Python: 10 tys. 0,018 s; 50 274 0,082 s; 100 tys. 0,167 s; 500 tys. 0,843 s; 1 mln 2,037 s. Referencja SQL w jednorazowej bazie SQLite (wyłącznie fixture testowe): stare CTE pierwsze 10 001 ID 0,472 s; nowy odczyt pierwsze 10 001 pełnych rekordów 0,103 s; komplet 50 274 rekordów w sześciu stronach 0,406 s. Wyniki identyczne dla tego zbioru; testy z danymi mieszanymi również porównują stary i nowy algorytm, obie kolejności i kolejne strony. Pomiar nie obejmuje rzeczywistego MariaDB, HTTP i przeglądarki. Nie jest gwarancją czasu produkcyjnego.

## Kontrola po aktualizacji

1. Otworzyć archiwum kamery z 50 tys. historycznych zdarzeń, sprawdzić oś i listę, wszystkie strony, filtry, skok do zdarzenia.
2. Sprawdzić generowanie nowych znaczników po aktualizacji (nie liczyć doby sprzed aktualizacji razem z nowymi). Zapytanie tylko do odczytu:

```sql
SELECT c.slug,e.source,e.event_type,COUNT(*) AS events,
       SUM(e.ended_at-e.started_at<2) AS shorter_than_2s,
       ROUND(AVG(e.ended_at-e.started_at),2) AS avg_seconds
FROM event_markers e JOIN cameras c ON c.id=e.camera_id
WHERE e.source='camera-object'
  AND e.started_at>=UNIX_TIMESTAMP()-3600
GROUP BY c.slug,e.source,e.event_type
ORDER BY c.slug,e.event_type;
```

Wyniki sprzed aktualizacji będą nadal widoczne w tym ruchomym oknie. Dla nowych znaczników `camera-object` oczekiwany czas minimum 2 s. Brak gwarancji liczby zdarzeń, zależy od metadanych kamery. `bash healthcheck.sh` pozostaje bez opcji.

## Testy i ograniczenia

Pełna regresja: 632 zaliczone, 112 pominiętych, 194 podtesty zaliczone, 63,64 s. JavaScript 4/4; kompilacja Python, składnia Bash i macierz wymagań 80/80 poprawne. Dwa nowe scenariusze InnoDB są obowiązkowe w `scripts/mariadb_acceptance.py`. Rzeczywisty serwer i konektor MariaDB oraz systemd nie są dostępne lokalnie; nie przeprowadzono odbioru Ubuntu, rzeczywistych kamer i odtwarzacza produkcyjnego. Nie wykonywano aktualizacji na produkcji. Bez publikacji zdalnej.
