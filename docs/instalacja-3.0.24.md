# Sunhill NVR 3.0.24 - ciągłość potwierdzonych profili Baichuan

Kandydat na bazie 3.0.23 (`5ef2415f43ce2ca1f5d00f24be93a40ac403570c`); suma SHA-256 i zgodność wszystkich 395 śledzonych plików z paczką bazową sprawdzone. Porównanie z SQLite 2.0.8 (`50e385035f60596d1d5a871de103bd533821a859`).

## Aktualizacja

```bash
sha256sum -c sunhill-nvr-3.0.24.sha256
tar -xzf sunhill-nvr-3.0.24.tar.gz
cd sunhill-nvr-3.0.24
bash install.sh --update
```

Bez wersji pośredniej przy zgodnym schemacie 3.x. Odbiór rzeczywistego Ubuntu/MariaDB i kamer pozostaje otwarty.

## Porównanie źródeł

| Mechanizm | SQLite 2.0.8 | MariaDB 3.0.23 | 3.0.24 |
|---|---|---|---|
| `decode_boxes`, LZ4, współrzędne, zegar kamery | pierwotne | identyczne | identyczne |
| `preview_request`, `read_preview`, autoryzacja Baichuan | pierwotne | identyczne | identyczne |
| Parser ONVIF, `ObservationRate`, `NativeFusion` | pierwotne | identyczne | identyczne |
| Wybór MAIN/SUB wg pozytywnego dowodu dla konfiguracji kamery | obecny | identyczny | zachowany |
| Czas rozpoznania niepotwierdzonego profilu | 15 s | 30 s | 30 s |
| Potwierdzony profil po restarcie, jeszcze bez AI Mark | przerywany po 15 s | przerywany po 30 s | nie przerywamy z tego powodu, gdy odebrano poprawną klatkę BcMedia wideo |
| Po pierwszym rozpoznanym AI Mark w sesji | rozłączenie po 15 s bez kolejnego | brak tego timeoutu | bez zmian |
| Rzeczywisty błąd transportu | fallback | fallback, adaptacyjne retry | bez zmian |
| Zapis | SQLite, połączenie per próbka, `BEGIN IMMEDIATE` | MariaDB, połączenie wątku, blokada kamery i transakcje | bez zmian |
| Błąd bazy | mógł zerwać subskrypcję | izolowany od transportu | bez zmian |
| Historia i frontend | 64 pierwsze próbki, live 1 s | do 64 próbek w każdą stronę, live 500 ms | bez zmian |

## Potwierdzony defekt

W produkcji wszystkie 11 kamer posiada `baichuan_main_boxes` oraz `baichuan_boxes`, wszystkie 2432 zapisane próbki ostatnich 5 minut pochodziły z MAIN i zawierały obiekty. Pięć kamer miało status unavailable, trzy aktualne i trzy active ze starymi próbkami; MAIN i SUB kamer .11/.14/.16/.17/.31 raportowały `no native AI Mark data`. ONVIF bez zaakceptowanych obserwacji w badanym oknie; brak raportowanych błędów DB w przedstawionym wycinku logów.

3.0.23 uznawała profil za potwierdzony tylko po pierwszej rozpoznanej obserwacji w bieżącym połączeniu, ignorując istniejący pozytywny dowód obsługi profilu przy decyzji o timeoutcie. To powoduje ponowne rozpoznawanie MAIN i przełączanie na SUB nawet gdy poprawnie odbieramy wideo. 3.0.24 przekazuje istniejący dowód do odbiornika; po odebraniu kompletnej poprawnie sformatowanej klatki wideo nie stosuje timeoutu braku AI Mark do znanego profilu. Brak wideo nadal oznacza ograniczoną próbę; błędy transportu lub parsera nadal wywołują fallback. Nie wytwarzamy pustych obserwacji, nie zmieniamy świeżości UI ani statusu na podstawie samego wideo.

Ten defekt istniał również w SQLite; nie dowodzi, dlaczego na wcześniejszej instalacji ramki były częstsze. Nie ma materiału z fizycznych kamer pozwalającego ustalić, czy brak AI Mark wynika z ich nadawania, czy nierozpoznanego formatu danych. Jeżeli potwierdzony profil nadal dostarcza wideo bez rozpoznawalnych AI Mark, aplikacja nie może stworzyć poprawnych ramek. Nie zwiększono częstotliwości zapisu historii, liczby połączeń ani diagnostyki; dłuższe utrzymanie istniejącego strumienia może zwiększyć czas transmisji i liczbę rzeczywiście otrzymanych próbek względem niesprawnej wersji. Brak zmiany konfiguracji kamer, schematu, progu AI 2 s, retencji, nagrywania, stagingu, rotacji, backupu, eksportu, HA ani UI 3.0.23.

## Odbiór

Bez dodatkowych narzędzi diagnostycznych: obserwować live oraz archiwum, szczególnie .31, podczas naturalnej detekcji. Istniejące logi i SQL z 3.0.23 pozostają dostępne. Status `active` nie jest dowodem świeżych ramek. Fizyczna weryfikacja nadal otwarta.

## Testy

`tests/test_metadata_324.py`: pięć przypadków lokalnych (znany profil i pierwsza obserwacja po długim okresie ciszy, ograniczona próba bez klatki wideo, pełna klatka vs fragment, rzeczywisty typ wyjątku timeoutu, przekazanie dowodu i fallback w workerze). Pięć istniejących testów `test_metadata_323.py` zachowanych. Testy celowane 10/10. JavaScript 4/4; składnia Bash i kompilacja Python poprawne. Wynik pełnej regresji: Pełna regresja: 642 zaliczone, 113 pominiętych, 194 podtesty zaliczone (67,17 s); macierz wymagań 80/80 zgodna, statusy 75 K i 5 C.
