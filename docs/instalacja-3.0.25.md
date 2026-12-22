# Sunhill NVR 3.0.25 - aktualizacja z 3.0.24

Kandydat do testów z 21 grudnia 2026 r. Zawiera wszystkie dziewięć poprawek z audytu w jednym commicie na bazie `c7adf227a41f932b5a4ee2affe994b458239cc8a`. Wymaga działającej instalacji 3.x z natywną MariaDB i zgodnym schematem. Nie zawiera migracji z SQLite.

## Przed aktualizacją

Pakiet nie przeszedł jeszcze pełnego odbioru Ubuntu 26.04, MariaDB, Chrome i rzeczywistych kamer. Najpierw sprawdź wersję na odizolowanej maszynie z kopią instalacji, w tym odtworzenie poprzedniej wersji. Na właściwą aktualizację zaplanuj przerwę w zapisie. Przed migracją instalator zatrzymuje usługi i wykonuje kopię bazy. Czas operacji zależy m.in. od rozmiaru historii.

## Polecenia

Umieść archiwum i plik sumy w tym samym katalogu. Jako root w tym katalogu wykonaj poniższe polecenia. Kolejny krok uruchomi się po powodzeniu poprzedniego.

```bash
sha256sum -c sunhill-nvr-3.0.25.sha256 &&
tar -xzf sunhill-nvr-3.0.25.tar.gz &&
cd sunhill-nvr-3.0.25 &&
bash install.sh --update
```

Nie potrzeba wersji pośredniej z 3.0.24. Nie zmieniaj ręcznie SQL, zawartości stagingu ani parametrów kamer. Aktualizacja nie odtwarza współrzędnych usuniętych przez wcześniejsze wersje.

## Kontrola po aktualizacji

1. Odśwież stronę i sprawdź numer 3.0.25. Sprawdź bieżący obraz i pojawienie się nowych segmentów w archiwum.
2. Przy naturalnej detekcji na kamerze .31 porównaj live i ten sam moment w archiwum na komputerze. Sam ruch nie gwarantuje współrzędnych obiektu. Tryb mobilny zachowuje dotychczasowe ograniczenia.
3. Na dniu z dużą liczbą zdarzeń sprawdź listę, kolejne strony i oś czasu. Dla archiwum synchronicznego sprawdź przewijanie i powrót ramek po zmianie czasu.
4. Dla segmentu 60 s najkrótszy efektywny próg braku nagrań wynosi 180 s. Domyślne 900 s pozostaje bez zmian. Zarządzane powiadomienia podczas aktualizacji są wyciszane do 300 s po zakończeniu prawidłowo oznaczonych prac.
5. Opcjonalnie w katalogu paczki uruchom jednorazową kontrolę. Skrypt sprawdza m.in. historię w bazie oraz dekodowanie obrazu.

```bash
bash healthcheck.sh
```

Dla archiwum i stagingu mała rezerwa procentowa przy zachowaniu progu nagrywania oznacza ostrzeżenie. Spadek poniżej progu nagrywania oznacza błąd. Kontrole systemu, bazy i eksportu pozostają niezależne.

## Zakres zmian

| Obszar | Działanie |
|---|---|
| Indeks i retencja | Świeżo skopiowany historyczny plik odkłada ukończenie swojego dnia. Przed kasowaniem metadanych po skanie aplikacja sprawdza pokrycie na dysku i zmiany w katalogach. |
| Nagrywanie | Błąd starego pliku nie blokuje nadzoru bieżącej sesji. Awaria wspólnego magazynu nadal wstrzymuje bezcelowe restarty. |
| AI | Odbiornik kontroluje ciągłość wideo także przy trwającym audio. Zachowano spokojny obraz, próg zdarzeń 2 s i dotychczasową częstość zapisu. |
| Interfejs | Limit żądania ramek wynosi 3 s w live i 5 s w archiwum synchronicznym. Przeterminowane ramki live znikają. |
| Home Assistant | Po każdej wysyłce system ponownie ustala aktualne alarmy i skład grup. Zachowano dotychczasowy format powiadomień. |
| Zdarzenia | Odczyt w partiach uwzględnia wcześniejsze przedziały nakładające się na wyniki, uprawnienia, zdarzenia przez północ i wspólną sekundę rozpoczęcia. |
| Testy | Test 11 kamer z logowaniem i odczytem MP4 przez HTTP przeniesiono do obowiązkowego zadania z jednorazową MariaDB. |

Wydanie nie dodaje tabel diagnostycznych, nowych subskrypcji kamer ani cyklicznych przypomnień HA. Wyniki lokalnej weryfikacji i otwarte warunki odbioru znajdują się w `STATUS.md` oraz `HANDOVER.md` w paczce.
