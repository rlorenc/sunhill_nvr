# Poprawki poaudytowe 1.3.4

## 1.3.4 - kandydat instalacyjny (baza a794079)

- Poprawki poaudytowe: usunięto limit 32 kamer w workerach natywnych alarmów i współrzędnych; start maks. 8 nowych wątków na cykl 5 s na worker, rotacyjnie. Nadal jeden wątek/sesja na kamerę w każdym workerze, bez gwarancji wydajności przy dowolnej liczbie kamer. Test 41 kamer z zastępczymi wątkami, nie test fizycznego obciążenia.
- Archiwum wielokamerowe: ramki z zapisanych natywnych obserwacji, per kamera, dopasowanie UTC do pozycji odtwarzacza z tolerancją 600 ms, wspólna preferencja użytkownika, brak ramek w lukach/niejednoznacznym czasie i ochrona przed spóźnionymi odpowiedziami. Bez analizy obrazu; synchronizacja nie jest co do klatki.
- Znaczniki klas obiektów z kamery, łączenie kolejnych obserwacji tej samej klasy i sesji, bez fikcyjnego ciągłego alarmu; pomijanie w API znaczników w pełni pokrytych alarmem tej samej klasy. Częściowe nakładanie nadal możliwe. Zdarzenia przecinające północ widoczne także w dniu kontynuacji, rzeczywisty początek zachowany. Współrzędne Baichuan wyłącznie z jawnego rozmiaru klatki analitycznej lub rozmiaru potwierdzonego w tej samej sesji, bez domyślnego 896x480.
- ONVIF PullPoint jako trzecia ścieżka alarmów po Baichuan/CGI, tylko jawne stany znanych tematów ruchu i sabotażu, potwierdzone jedno źródło obrazu Media1. Ograniczona subskrypcja, odnowienie, zamknięcie i kontrola adresu tej samej kamery. Nie jest to pełna obsługa wszystkich tematów, wielokanałowych urządzeń ani równoległa fuzja metadanych: nadal jeden transport współrzędnych na kamerę. Odbiór fizyczny otwarty.
- Discovery: URL RTSP z hasłem w stdin FFprobe zamiast argv (opcja -/i; sprawdzono z FFprobe 7.1.5 i syntetycznym RTSP). Retencja uwzględnia nowe znaczniki i pomija skan pokrycia dla zakresu bez metadanych, bez zmiany atomowości; pomiary czasu blokad na dużym archiwum otwarte. Zachowano schemat SQLite, RTSP-only, camera-native only, format plików, ochronę nagrań, aktualizację i rollback. Wzmianki FTP w historii sprzed 1.1.6 są wyłącznie historyczne, nie stanowią obowiązującego wymagania.
- Weryfikacja: 820 testów Pythona, 817 zaliczonych, 3 pominięte, zero błędów (120,490 s); 10/10 celowanych; Chromium sync_layout (11 kamer, 10 MP4 i ramki), detection_boxes, live_startup, archive_buffer, DOM i składnia JS zaliczone. 80 pozycji macierzy zgodne, 75 K/5 C, bez podnoszenia statusów. Pozostały: równoległe uzupełnianie metadanych ONVIF/Baichuan, pomiary blokad SQLite i zasobów na serwerze, odbiór modeli kamer/ONVIF, Safari, CI Ubuntu 26.04, testy 24 h/72 h/7 dni. Nie publikowano zdalnie ani nie modyfikowano instalacji produkcyjnej.


## Odbiór

`PYTHONPATH=src python -m unittest discover -s tests -v`

`node tests/browser_smoke.js`

`python tests/sync_layout_browser.py`

Nie zmieniać wersji 1.3.3 ani jej tagu. Odbiór integracyjny według docs/stability-acceptance-1.3.3.md.
