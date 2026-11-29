# Natywne metadane i alarmy 1.3.5

## Zakres

- Oddzielne sesje metadanych ONVIF i Baichuan, jeden cache ostatniej obserwacji każdego źródła na kamerę, serializacja zapisów per kamera. Baichuan jest preferowany na substreamie z dotychczasowym fallbackiem na main; jest sprawdzany dla potwierdzonego Reolink lub gdy producent nieznany i brak obserwacji ONVIF. Identyfikacja producenta i możliwości jest sprawdzana przy kolejnych próbach. Bez zmiany RTSP nagrywania, bez analizy pikseli, bez dodatkowego FFmpeg. Dodatkowa sesja ONVIF zwiększa liczbę połączeń; BcMedia nadal przesyła skompresowany obraz, który jest odrzucany.
- Fuzja: tylko ta sama kamera i różnica znaczników do 600 ms, odrzucone przeterminowane i cofające się obserwacje. Oryginalne prostokąty i klasy zachowane. Deduplikacja wyłącznie między źródłami, jedno-do-jednego, przy zgodnej klasie i IoU >= 0,65. Preferowany rekord ONVIF (ID obiektu i ewentualny numer tablicy); Baichuan bez stabilnego ID nie generuje śladu. ID w połączonej obserwacji kwalifikowane nazwą źródła; nie przypisuje się nowej tożsamości. Przy przekroczeniu budżetu 65536 par zachowane wszystkie ramki. Progi są decyzjami implementacyjnymi, do sprawdzenia na rzeczywistych kamerach. Nie jest to identyfikacja tej samej osoby/pojazdu ani synchronizacja co do klatki.
- Niezmienione obserwacje: limit publikacji w stabilnym stanie 5 Hz aktywne, 1 Hz puste; zmiana klasy/ID/źródła może spowodować natychmiastowy dodatkowy zapis. Pamięć ostatniej obserwacji ograniczona do dwóch ramek per kamera, z dotychczasowymi limitami rozmiarów protokołów. Nie rekonstruujemy historycznych metadanych. Zapis w istniejących tabelach SQLite; aktywne transporty widoczne w diagnostyce, bez zmian API i schematu.
- Alarmy: Baichuan z fallbackiem CGI, osobny ONVIF PullPoint jeśli skonfigurowano adres ONVIF. Każdy protokół zamyka wyłącznie własne alarmy, również po błędzie i rozłączeniu. Zapis zachowuje oryginalne źródła. API listy zdarzeń i archiwum pomija w pełni pokryte natywne przedziały tej samej klasy z innego źródła, przy równych granicach preferuje aktywny alarm, następnie Reolink, ONVIF, klasę obiektu. Częściowo nakładające się przedziały pozostają osobne, aby nie ukryć prawdziwego zdarzenia; zewnętrzne alarmy i dane tablic pozostają niezależne.
- ONVIF: dodatkowe jawne tematy Reolink `RuleEngine/MyRuleDetector/{PeopleDetect,VehicleDetect,DogCatDetect,FaceDetect}` ze stanem `State`; standardowy `RuleEngine/ObjectDetection/Object` i lista `ClassTypes` (Person, Vehicle, Animal, Face). Pusta lista kończy wyłącznie poprzednio zgłoszone klasy danej reguły. Nie uznajemy wykrycia tablicy za odczyt jej numeru ani wykrycia twarzy za rozpoznanie osoby. Nie obsługujemy dowolnych nieznanych tematów, zdarzeń jednorazowych ANPR/identyfikacji, wielu źródeł wideo za jednym endpointem ani usuniętych typów zdarzeń. Nadal tylko potwierdzone możliwości w UI.

Źródła formatu: [ONVIF Analytics 22.06, A.7 Object Detection](https://www.onvif.org/specs/2206/Analytics.html), [przykład PeopleDetect i State z urządzenia Reolink](https://community.reolink.com/topic/9110/onvif-documentation/1), [obsługa nazw tematów w Scrypted](https://github.com/koush/scrypted/blob/main/plugins/reolink/src/main.ts). To źródła interoperacyjności, a nie certyfikacja ONVIF M/T ani dowód obsługi na każdej kamerze.

## Weryfikacja i odbiór sprzętowy

`PYTHONPATH=src:tests python -m unittest test_native_fusion test_camera_events test_onvif_events test_object_analytics test_baichuan_metadata test_camera_statistics test_native_post_audit`

`PYTHONPATH=src python -m unittest discover -s tests -v`

`python tests/detection_boxes_browser.py && python tests/sync_layout_browser.py && python tests/live_diagnostics_browser.py`

Przed oznaczeniem wydania jako zweryfikowanego konieczne: fizyczny Reolink i ONVIF, zgodność kadrów main/sub, obciążenie kamery i serwera przy równoległych sesjach, opóźnienie metadanych, testy SQLite na realnym archiwum, Safari, rzeczywiste CI Ubuntu 26.04 oraz 24 h/72 h/7 dni według `docs/stability-acceptance-1.3.3.md`. Brak pomiaru produkcyjnego; nie ustala się dalszych zmian parametrów na podstawie samych symulacji.
