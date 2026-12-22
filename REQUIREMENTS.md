# Wymagania Sunhill NVR

## 3.0.26 - decyzje z 22 grudnia 2026 r.

Nagrywanie i przyjęcie alarmu mają pierwszeństwo przed zwykłą retencją. Nowe zlecenie odsuwa jej wznowienie o 300 s. Duplikat nie przedłuża pauzy. Niezabezpieczony materiał po nieudanej kopii pozostaje chroniony bezterminowo, nawet po zakończeniu ponowień. Przy krytycznym braku miejsca należy odzyskiwać przestrzeń wyłącznie z niechronionych plików i zawiadomić HA, gdy to nie wystarcza. Administrator potrzebuje jednego widoku zabezpieczeń. Zwolnienie wybranego zabezpieczenia nie może kasować nagrania, anulować innych zabezpieczeń ani dotyczyć podmienionego pliku. Zmiana nie wymaga modyfikacji HA. Przed przekazaniem wymagane są zielone testy InnoDB i install-smoke.

## 3.0.25 - decyzja użytkownika

Wszystkie dziewięć poprawek z audytu 3.0.24 ma trafić do jednego commitu. Zachować istniejące funkcje i zrezygnować z dodatkowej telemetrii. Zakres i numeracja 80 wymagań pozostają bez zmian.

## 3.0.24 - decyzja użytkownika

Porównać ostatnią wersję SQLite 2.0.8 z 3.0.23 i poprawić potwierdzone problemy ciągłości ramek. Nie dodawać diagnostyki, liczników, nowych tabel, połączeń ani dodatkowej częstotliwości zapisu metadanych. Zachować próg AI 2 s, zmiany odtwarzacza 3.0.23 i pozostałe mechanizmy NVR. Odbiór fizycznych kamer nadal wymagany.

## 3.0.23 - decyzja użytkownika

Naprawić ciągłość natywnych ramek AI na żywo i w archiwum, uwzględnić regresję po migracji SQLite na MariaDB. Odróżnić brak obserwacji od awarii połączenia, logować rzeczywiste problemy bez sekretów, przywracać połączenia adaptacyjnie, pobierać właściwe ramki wokół czasu odtwarzania i zachować jawne puste obserwacje. Nie zwiększać częstotliwości zapisu metadanych, nie zmieniać progu zdarzeń AI 2 s, nie wprowadzać puli MariaDB ani zmian schematu, zachować pozostałe mechanizmy NVR i politykę HA. Odbiór na kamerach i MariaDB pozostaje do weryfikacji.

## 3.0.22 - decyzja użytkownika

Naprawić kosztowny odczyt zdarzeń archiwum i generowanie bardzo krótkich znaczników AI: minimum 2 s obserwacji, przerwa do 2 s dla kontynuacji tej samej tożsamości; bez wymyślania ID, bez usuwania istniejących danych, zachować ramki, surową historię, zdarzenia Reolink/ONVIF i HA. Zachować paginację, filtry, dostęp i deduplikację, bez zmian pozostałych mechanizmów oraz schematu MariaDB. Odbiór wydajności produkcyjnej pozostaje do weryfikacji.

## 3.0.21 - decyzja użytkownika

Nie zmieniać sprawnie działającego nagrywania, FFmpeg, stagingu i sprzątania, rotacji, indeksu, backupu ani schematu MariaDB. Ograniczyć wyłącznie alarmy HA: potwierdzone bieżące awarie, bez powiadomień o pojedynczym błędzie, starych plikach i skutkach aktualizacji, bez cyklicznych przypomnień, agregować gotowe zdarzenia wielu kamer; powiadomienie o przywróceniu wyłącznie po dostarczonym alarmie. Surowa diagnostyka pozostaje dostępna. Progi zgodnie z opisem 3.0.21 w SPECIFICATION.md.

## 3.0.20 - decyzja użytkownika

Bezpośrednia aktualizacja z 3.0.16 i recovery 3.0.1 do 3.0.19 lub nowszej, zwykłym `bash install.sh --update`, bez wydań pośrednich i ręcznej wymiany recovery. Zachować bezpieczeństwo i dane.

## 3.0.19 - decyzja użytkownika

Naprawić aktualizator, w tym konflikt timera, diagnostykę przyczyn rollbacku, zgodność Gunicorn 25.1.0 oraz automatyczne odświeżanie przypiętego recovery przy zwykłych aktualizacjach. Zachować rollback, dotychczasowe zabezpieczenia, konfigurację, bazę i nagrania; żadnych zmian backendu NVR.

## 3.0.18 - decyzja użytkownika

Jeden skrypt `healthcheck.sh` bez opcji. Domyślnie wykonuje wszystkie sekcje pełnego audytu, w tym kontrolę JSON historii AI, RTSP, porównanie archiwum z bazą oraz rozmiary MariaDB. Szczegółowe polecenia pojawiają się przy problemach. Zachować bezpieczeństwo i zakres 3.0.17.

## 3.0.17 - decyzja użytkownika

Jeden skrypt diagnostyczny uruchamiany na NVR: stan usług, logi, kamery a baza i pliki, dane bazy, błędy i kolejki, jawny wynik z poleceniami szczegółowymi; w tym pełny raport rozmiaru bazy i tabel. Zachować bezpieczeństwo i dotychczasowe funkcjonalności.

## 3.0.16 - decyzja użytkownika

Równoległa indeksacja historyczna i dynamiczna współbieżność, asynchroniczne przygotowanie rotacji, niezależne incydenty backupu, sprzątanie osieroconych rezerwacji i diagnostyka fragmentacji MariaDB. Bez puli połączeń MariaDB i zmian max_connections (użytkownik samodzielnie ustala limit), bez panelu i automatycznej modyfikacji historycznych MP4. Zachować funkcjonalność, bezpieczeństwo i zgodność aktualizacji. Odbiór rzeczywisty i stabilizacja pozostają otwarte.

## 3.0.14 - decyzja użytkownika

Połączyć wszystkie punkty wysokiego i krytycznego priorytetu: trwałą kolejkę backupu, reuse sesji FTP/SFTP, ograniczenie blokad i globalnej alokacji ID, niezależną retencję metadanych oraz rzeczywisty odbiór MariaDB/Ubuntu. Zachować bezpieczeństwo i zgodność. Punkty średnie/niskie oraz panel monitoringu odłożone. Niezamknięte warunki opisano w instrukcji wydania.

## 3.0.13 - decyzja użytkownika

Numer 3.0.13 przeznaczyć na dalszą optymalizację backendu: rezerwacje eksportu, trend rotacji, potok sondowania, backup, wspólny budżet i audyt synchronizacji/retencji. Panel wydajności pozostaje odłożony bez terminu. Zachować bezpieczeństwo i dotychczasowe funkcje; zakres wykonany i otwarty opisano w instrukcji wydania.

## 3.0.12 - decyzja użytkownika

Realizować adaptacyjne procesy pomocnicze: backup, eksport, priorytet nagrywania/rotacji i ograniczenie obciążenia. Zachować bezpieczeństwo, deduplikację, API i dotychczasowe funkcje. Panel monitoringu 3.0.13 pozostaje odłożony bez terminu. Szczegółowy odbiór oraz otwarte ograniczenia w specyfikacji i instrukcji wydania.

## 3.0.11 - decyzja użytkownika

Realizować połączony zakres dawnej 3.0.13 i 3.0.14: odporność nagrywania, PTS/DTS, indeksacja i retencja danych. Zachować oryginały, funkcjonalność, ochronę nagrań i deduplikację. 3.0.12 pozostaje optymalizacją pozostałych workerów. Nie realizować na razie panelu wydajności (3.0.13).

## 3.0.10 - decyzja użytkownika

Połączyć dawną 3.0.10 (rotacja) i 3.0.12 (współbieżność MariaDB). Usunąć zbędne blokowanie rotacji przez niepełny indeks, zapewnić bezpieczny powrót po restarcie MariaDB, zachować ochronę i wszystkie funkcje, dynamiczne parametry panelu. Następna 3.0.11 łączy nagrywanie/PTS i retencję, 3.0.12 pozostałe workery; panel wydajności odłożony bez terminu.

## 3.0.8 - decyzja użytkownika (poz. 28, 35, 50, 62–72)

Przeprowadzić szerszą optymalizację rotacji, retencji metadanych i indeksacji oraz audyt współbieżności i rozrostu MariaDB. Zachować dynamiczne progi panelu, wszystkie dotychczasowe zabezpieczenia i funkcje, nie wprowadzać niezależnego limitu wieku danych.

## 3.0.7 - decyzja użytkownika (poz. 62, 65, 66)

Wielkość partii rotacji i próg uruchomienia mają wynikać z bieżącego minimum i bufora ustawionego w panelu oraz rzeczywiście odzyskanych bajtów, bez stałych limitów 8/32 plików i 1 GB. Zachować bezpieczeństwo, pełny podgląd, priorytet nagrywania i powiązanie retencji z nagraniami.

## 3.0.6 - decyzja użytkownika (poz. 50, 62–66, 68–72)

Częstsza rotacja plików i odpowiadających danych MariaDB, w mniejszych partiach zamiast dużych jednorazowych operacji. Zachować skonfigurowane minimum i bufor, priorytet nagrywania, ochronę nagrań, podgląd i wszystkie kontrole bezpieczeństwa; nie wprowadzać niezależnego limitu wieku metadanych. Dobór parametrów początkowych do pomiaru na docelowym serwerze opisano w specyfikacji.

## 3.0.4 - decyzja użytkownika (poz. 28, 30, 35, 63, 67, 76, 77)

Usunąć lawinę alarmów publikacji podczas rotacji i odbudowy indeksu, ograniczyć zbędne skanowanie `/proc`, zachować priorytet nagrywania i wszystkie zabezpieczenia przed publikacją/usuwaniem otwartych plików. Nie zmieniać ustawionych segmentów 900 s, progów miejsca, API, formatu powiadomień, schematu ani innych funkcji. Chwilowa blokada nie jest trwałym błędem; powtarzające się opóźnienie niezmienionego segmentu od 30 s oraz rzeczywiste błędy są zgłaszane. Nie wyłączać alarmów programowo.

## 3.0.3 - decyzja użytkownika (poz. 41)

Pojedynczy pasek archiwum desktopowego z selektorem czterech sześciogodzinnych zakresów jak w wersji mobilnej. Zachować zdarzenia, ochronę nagrań, luki, podgląd klatek, wybór zakresu eksportu i dotychczasowe przewijanie; zakres automatycznie podąża za czasem odtwarzania. Zastępuje dwa paski 3.0.2; pozostałe funkcje bez zmian.

## 3.0.0 - decyzja użytkownika: wyłącznie natywna MariaDB

Nowa instalacja od zera, bez migracji i bez plikowego silnika bazodanowego. 48 tabel InnoDB w `src/sunhill_nvr/schema.sql`, rewizja 1; `scripts/mariadb_install.py` tworzy pusty dedykowany schemat/konto, a `native_schema.py` kontroluje jego kompletność. Jedyny transport zapisu RTSP, zachowane MP4, indeksowanie, ochrona i rotacja, API backupu i HA, aktualizacje oraz rollback zgodnego schematu MariaDB. Nie importuje historycznej konfiguracji i metadanych 2.x. Brak zmian funkcji poza usunięciem poprzedniego backendu/konwersji i niezgodnych aktualizacji. Dotychczasowy status konserwacji WWW bez zmian (konsola). Wpisy 2.x poniżej są historią, nie instrukcją instalacji 3.0.0.

Odbiór: kod kandydata, rzeczywiste CI/InnoDB 3.0.0 jeszcze nieuruchomione. Historyczny wynik 2.1.0 nie zalicza nowej wersji. Regresje zależne od usuniętego backendu zachowane w `tests/legacy_2x`, wyłączone jawnie z odbioru do czasu przeniesienia. Nie podnosimy żadnego z 80 statusów. [Instrukcja](docs/instalacja-3.0.0.md).


## 2.0.8 - decyzja użytkownika

- Decyzja użytkownika: klasyfikacja kopii według pokrycia niezależnie dla każdej wymaganej kamery; pojedyncza luka wewnętrzna do 3 s i suma wszystkich luk do 1% żądanego zakresu (oba limity włącznie), bez tolerancji luk brzegowych lub nierozwiązanych transferów. Dla 240 s efektywny limit to 2,4 s. Zatwierdzono 3 s jako nadrzędny limit wobec niespójnych przykładów 1 i 2 s. Zachować pełne gaps, unikalne pokrycie, manifest, statusy REST/HA, wybór i oczekiwanie na segmenty, deduplikację i oryginalne MP4. Bez migracji bazy i zmian konfiguracji HA.


## 2.0.7 - decyzja użytkownika

- Nowe incydenty: `{directory}/{incident_id}/{camera_id}_{camera_name}/{filename}.mp4`, bez katalogów technicznych i dat; oryginalna nazwa z offsetem, nazwa kamery ustalona przy pierwszym zleceniu w incydencie, transliteracja i walidacja ścieżek. Kolizje rozwiązywać deterministycznie i trwale przed transferem; nie nadpisywać dowodów. Zachować deduplikację, sumy, statystyki, obsługę aliasów, retry, restart, protokoły i diagnostykę. Stare incydenty i ścieżki bez zmian, migracja rozszerzająca. Manifesty pod `events`, kontrakt REST i integracja HA bez zmian. Bez nowego panelu WWW i bez modyfikacji `.htaccess`. Testy i ograniczenia: [STATUS](STATUS.md), [API](docs/backup-api.md). Pozostałe wymagania bez zmian.

## 2.0.6 - kandydat instalacyjny (baza 523e859)

- Decyzja użytkownika: całkowicie wycofać integrację Fully Kiosk z powodu niestabilności tabletów. Przywrócono drzewo kodu i testów z v2.0.3 (a8d4ab1), z wyjątkiem numeru wersji. Brak innych zmian funkcjonalnych między 2.0.3 a 2.0.5 poza obsługą tabletów. Usunięto producenta JPEG, ochronę FPS, obsługę URI fullykiosk, formularze i API tabletów, specjalne aliasy go2rtc oraz dedykowane testy i instrukcję. Historia Git 2.0.4/2.0.5 zachowana; wcześniejsze wpisy dotyczące tabletów są historyczne i nie obowiązują.
- Przed aktualizacją, jeszcze w 2.0.5, usuń wszystkie źródła tabletów z konfiguracji (Administracja → Kamery). Samo wyłączenie nie wystarczy: generator waliduje także wyłączone źródła. Zabezpiecz potrzebne nagrania tabletów, kopię bazy i konfiguracji przed usunięciem; usunięcie kamery kasuje jej konfigurację i powiązane dane, nie usuwa fizycznych MP4. Sprawdź brak tabletów w aktywnym go2rtc i wykonaj zwykłe `bash install.sh --update` z 2.0.6. Bez automatycznej migracji, kasowania plików lub zmiany schematu SQLite. Historyczne pliki stanu ochronnego mogą pozostać nieużywane. Integracja Fully Kiosk z HA niezależna od NVR; Remote Admin pozostawić aktywne, Visual Motion Detection wyłączyć tylko jeśli HA nie potrzebuje zdjęć/detekcji wizualnej.
- Odbiór lokalny: 94 testy Python i 5 subtestów (kamery, Live, reconcile, zdarzenia, diagnostyka, analityka, backup, monitoring, workery); cztery testy JS (browser_smoke, archive_watchdog, sync_seek, live_recovery), składnia JS i install.sh OK. Testy API i administracji test_web.py: 118 zaliczonych i 5 subtestów (łącznie 212 testów, 10 subtestów). Macierz 80 wymagań zgodna z 2.0.3, statusy bez zmian. Nie wykonano instalacji na docelowym serwerze, pełnej regresji, rzeczywistego odbioru kamer ani CI Ubuntu 26.04. Po aktualizacji sprawdzić konfigurację go2rtc, Live, nowe zamknięte segmenty wszystkich kamer RTSP, montaż, backup i HA. Bez publikacji zdalnej.

Decyzja użytkownika (2.0.3, poz. 3, 5, 8, 13, 80): HTTP lub HTTPS dla Bearer API kopii; w Integracjach pozostaje wyłącznie token kopii. Usunięcie WWW Sieć i dostęp, System, Dziennik i historii/anulowania zleceń kopii wraz z dedykowanym kodem; konfiguracja serwera i aktualizacje w konsoli, audyt wewnętrzny i monitoring zachowane.

Decyzja użytkownika (2.0.2): wspólny `incident_id` dla wielu `event_id`, trwała deduplikacja fizycznych segmentów MP4 w obrębie tego samego incydentu i celu, z uwzględnieniem rezerwacji transferów w toku; osobny manifest każdego zlecenia. HA zarządza identyfikatorem incydentu.

Decyzja użytkownika (2.0.1, poz. 19, 48, 52–55, 57): intuicyjny montaż desktop z powrotem do dowolnej kamery, automatyczny układ archiwum wielu kamer, doraźne powiększenie/zmniejszenie bez zapamiętywania rozmiarów. Mobile bez rozbudowy.

## 2.0.0 - kandydat instalacyjny (baza 1d8fd05)

- Na decyzję użytkownika: HA definiuje kamery, bezwzględny przedział czasu i poświadczenia/cel FTP, FTPS lub SFTP per zadanie. NVR wysyła oryginalne opublikowane MP4, także przyszłe segmenty, przez niezależny worker z trwałą kolejką SQLite (migracja 17). Brak globalnego limitu Mb/s; do czterech równoległych transferów. Brak S3, transkodowania i lokalnych kopii MP4.
- Dedykowany token Bearer przez HTTPS, generowany/unieważniany w desktopowej administracji; szyfrowanie poświadczeń Fernet z osobnym kluczem 0600, usuwanie pola po zakończeniu. FTP nieszyfrowany; FTPS weryfikuje certyfikat, SFTP weryfikuje przypięty odcisk klucza. Dedykowane API `recordings-range` usunięte, pozostałe API i odtwarzanie zachowane. Mobile bez nowych żądań i kontrolek.
- Zlecenia idempotentne, ponawiane po restarcie, ochrona oczekujących nagrań przed retencją z awaryjnym pierwszeństwem zapisu, manifest luk i lokalnych SHA256, kontrola zdalnego rozmiaru, powiadomienia `sunhill_nvr`. Anulowanie nie usuwa przesłanych plików. Nie ma osobnego endpointu testu połączenia. [Kontrakt i HA](docs/backup-api.md).
- Odbiór lokalny: 100 testów celowanych Python (6 kolejka/API, 4 transport, 11 baza, 26 zdrowie, 22 workery, 5 jednostki, 18 aktualizacja, 7 monitor usług, 1 usunięte API), FTP oraz oba tryby FTPS na lokalnym serwerze testowym, dotychczasowe testy JS. Brak Paramiko w środowisku testowym: nie wykonano połączenia SFTP. Brak pełnego odbioru systemd, HA, przeglądarki nowego panelu, CI Ubuntu 26.04, pełnej regresji i pomiaru pod obciążeniem produkcyjnym. Dotychczasowe 80 statusów K/C/N bez zmian; nowy moduł pozostaje kandydatem. Brak publikacji zdalnej.

Decyzja użytkownika (1.4.8, poz. 48, 52–55, 57): montaż wielokamerowy tylko w desktopowym archiwum wielu kamer, z ciągłą osią czasu i jednym eksportem MP4. Mobile pozostaje ograniczone do szybkiego przeglądania kamer i archiwum.

Decyzja użytkownika (1.3.0): cztery wydania zgodnie z [roadmapą 1.3](docs/roadmap-1.3.md). Rozszerzyć ochronę nagrań i diagnostykę strumieni; wykonać wszystkie prace jakościowe wskazane w kolejce. Pozostałe propozycje funkcjonalne poza zakresem. Zasada RTSP-only i camera-native pozostaje.

Decyzja użytkownika (27.11.2026, 1.1.9, poz. 18/19/48): automatyczny start podglądu po wejściu i odświeżeniu, płynność niskiej jakości, krótki status REC oraz wspólne skoki -60/-10/+10/+60 s w archiwum wielu kamer.

## 1.1.7 - kandydat instalacyjny (baza c76da45)

- Korekta na życzenie użytkownika (poz. 18/19): diagnoza sprzętu w SQLite nie wygasa po 24 godzinach i nie jest kasowana po poleceniach sterowania. Odcisk konfiguracji (RTSP/ONVIF, dane logowania, strumień pomocniczy) zmieniono do wersji 3, aby odświeżyć stare diagnozy jeden raz. Nowe kamery są sprawdzane po dodaniu przez GUI; istniejące i dodane przez API, bez GUI, są automatycznie diagnozowane przez worker stream-health od pierwszego uruchomienia (cykle 300 s, budżet planowania 60 s na cykl). Diagnozy częściowe są ponawiane z odstępem co najmniej 120 s, pełne jedynie przy zmianie konfiguracji lub ręcznej diagnozie. Zapis chroniony przed nadpisaniem wyniku spóźnioną diagnozą. Bez zmian schematu SQLite.
- Lumus/Baichuan: pozytywna obsługa reflektora bez odczytu jego stanu już nie blokuje sterowania. Jeden przycisk: przy nieznanym stanie pierwsze jawne polecenie włączenia, następnie przełączenie według odczytu urządzenia lub ostatniego potwierdzonego polecenia (oznaczonego `light_source=command`, z wyjaśnieniem w podpowiedzi). Brak potwierdzenia nie zmienia stanu. Przy otwarciu menu odczyt tylko stanu LED, jeśli poprzednio kamera go raportowała; nie jest to ponowna pełna diagnoza. Kamera bez odczytu fizycznego nie daje gwarancji synchronizacji z automatycznym reflektorem lub innymi aplikacjami. Brak potwierdzonej obsługi nadal ukrywa przycisk. RLC-510A zachowuje dotychczasowe ograniczenia. Audio, AI, zapis RTSP i rollback bez zmian.
- Weryfikacja: 102 testy celowane (101 regresyjnych i dodatkowy API LED bez readback), test DOM, Chromium live z 11 kamerami i stanem początkowo nieznanym, składnia JavaScript. Bez odbioru fizycznego Lumus, pełnej regresji i CI Ubuntu 26.04. Statusy K/C/N wszystkich 80 pozycji bez zmian. Brak publikacji zdalnej i zmian w produkcji.


Jedynym nadrzędnym źródłem treści uzgodnionych wymagań jest [SPECIFICATION.md](SPECIFICATION.md), zawierający wszystkie pozycje 1-80 wraz z wyłączeniami z zakresu. Nie tworzymy drugiej niezależnej kopii specyfikacji. Numeracja jest trwała; nie wolno usuwać lub scalać wymagań bez decyzji użytkownika.

| Numery | Obszar |
| --- | --- |
| 1-14 | Instalacja i dostęp |
| 15-38 | Kamery i zapis RTSP |
| 39-61 | Archiwum i eksport |
| 62-80 | Rotacja i monitoring |

Wyłączenia pozostają dokładnie takie jak w SPECIFICATION.md. Wycofanie nieudanej aktualizacji pozostaje wymagane. Zmiana zakresu wymaga jawnej decyzji użytkownika i wpisu w CHANGELOG.md.

Stan wykonania: [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md). Zasady utrzymywania dokumentacji: [AGENTS.md](AGENTS.md). Stan przekazania: [HANDOVER.md](HANDOVER.md).

Od 0.2.0 decyzją użytkownika: prosta instalacja bez flagi i klucza wydawcy, ręczne aktualizacje z TAR.GZ, numer wersji w aplikacji, trwałe dane w /opt/sunhill-nvr z możliwością niezależnego wskazania nagrań i eksportów w panelu. Zobacz punkty 1, 5, 8, 33 specyfikacji.

Decyzja użytkownika (25.11.2026, 0.2.10): minimum 6 znaków dla haseł administratora, użytkowników i kont FTP, bez wymogu znaków specjalnych; pozostają maksima 1024/128 i dotychczasowe zabezpieczenia. Punkty 4, 7–10, 26.

Decyzja użytkownika (25.11.2026, 0.2.12): dostęp po IP i domenie ma być niezależny, bez przekierowania z IP na domenę. Punkt 13: prywatny IPv4 HTTP (LAN/loopback); HTTPS domeny bez zmian.

Decyzja użytkownika (25.11.2026, 0.3.2): bez listy plików i bez wyświetlania UTC w archiwum; jedna oś całej doby, automatyczny start odtwarzania, pozostałe funkcje dostępne kontekstowo. Punkty 37, 39–43, 51.

Decyzja użytkownika (25.11.2026, 0.3.3): ręczna zmiana położenia i rozmiaru okien podglądu na żywo bez konieczności zapisu presetu; istniejące zapisane układy zachowane. Punkty 19, 22.

Decyzja użytkownika (0.3.6): dodać fizyczne sterowanie kamerą, w tym reflektor i zoom optyczny. Pierwszy adapter Reolink dla administratora; pozostałe protokoły i ruch kierunkowy do dalszej integracji. Punkty 19 i 80.

Decyzja administratora 0.3.12 (poz. 70): magazyn niezależny od fizycznego dysku, wymagany punkt montowania zamiast UUID; naprawa aktualizacji z terminalnego rollbacku bez kasowania danych.

Decyzja użytkownika 0.3.13 (poz. 35–36): przyrostowy import istniejących plików, ręczny zakres kamery i dat, wstrzymanie oraz postęp bez kasowania indeksu.

Decyzja użytkownika 0.3.17 (poz. 19, 22, 35, 63, 67, 68): dwuklik wideo Live powiększa i przywraca kafelek; automatyczne usuwanie potwierdzonych pustych nagrań podczas indeksowania po dodatkowej weryfikacji, natychmiastowa informacja o przyjęciu zlecenia.

Decyzja użytkownika 1.0.2 (poz. 1, 5, 39–40, 50): jedna dotychczasowa baza SQLite, natywne zdarzenia AI kamer Reolink zgodne z ich ustawieniami, historia i przejście do nagrania, prostokąty tylko z rzeczywistymi metadanymi, bez miniatur i dodatkowych plików zdarzeń; zachowana instalacja od zera.

Decyzje użytkownika 1.1.0 (poz. 1–2, 15–32, 39–50, 76, 80): jedno wydanie obejmujące dwukierunkowy głos, zoom cyfrowy i przesuwanie, trwały układ per użytkownik, wszystkie wykryte ramki, śledzenie, edytor reguł przestrzennych, przekroczenie linii, wtargnięcie, pozostawione przedmioty, zasłonięcie, rozpoznawanie twarzy i tablic, wyszukiwanie zmian w obszarze archiwum, restart i firmware kamer, rozszerzenia ONVIF M/T, wycofanie FTP, instalator i CI. Logo prowadzi do Live. Retencja metadanych wynika z faktycznie dostępnego archiwum; nie zmienia retencji MP4. Szczegóły implementacji, ograniczenia i odbiór: docs/analytics-1.1.0.md.

Decyzja użytkownika 1.1.2 (poz. 19/39/50): dodawanie i aktualizacja zdjęć profili twarzy w aplikacji WWW, również przez bezpośrednie połączenie w LAN; CLI pozostaje dostępne.

Decyzja użytkownika 1.1.3 (poz. 5): ręczny rollback/downgrade z konsoli i WWW, ostatnie pięć punktów z kopią SQLite i usług, automatyczne odzyskanie w razie błędu, bez operacji na plikach nagrań. Przywrócenie bazy wymaga potwierdzenia. Szczegóły i ograniczenia w SPECIFICATION.md i docs/rollback-1.1.3.md.

### 1.1.4 - zmiany uzgodnione 2026-11-27

- UI: kompaktowe ustawienia sprzętowe, menu użytkownika otwierane kliknięciem (ustawienia, wyloguj), brak osobnej zakładki zdarzeń; historia pozostaje. Legenda kolorów zdarzeń archiwum. `static/app.js`, `app.css`, `index.html`.
- Diagnoza urządzenia i zapis w SQLite (migracja 14); deklaracje możliwości Reolink, odczyt SDP G.711, usługi ONVIF; nie pokazujemy reflektora i talkback w RLC-510A. Restart oparty na dostępności usługi Device, firmware na deklaracji HTTPFirmwareUpgrade. `device_diagnosis.py`, `web.py`. Nie jest to certyfikacja wszystkich modeli ani odbiór sprzętowy.
- Lokalny obszar ruchu, niezależny od semantycznej klasyfikacji: `motion_boxes.py`, retencja powiązana z archiwum; 320x180, 2 fps, maksymalnie 32 kamery; nie rekonstruuje brakujących historycznych współrzędnych. Wydajność i jakość na realnym sprzęcie niezmierzone.
- Wycofano aktywne FTP: usunięto moduły kont i AppArmor FTP, API/GUI kont, polecenia konfiguratora; instalator i konfiguracja tylko RTSP. Zachowano historyczny schemat, migrację, niskopoziomowe szablony i odczyt stanu usług starszych wydań niezbędne dla zgodności/rollbacku; brak globalnego purge ProFTPD. `--resume` dla 0.2.x wymaga oryginalnego 1.1.3, potem `--update --rtsp-only`.
- Weryfikacja: 41 testów celowanych zaliczonych po poprawkach (`test_camera_diagnosis_motion`, `test_recovery_migration`, `test_rtsp_only_deployment`, `test_security.PasswordFormTests`, `test_cli`, 4 scenariusze `test_web`), browser smoke i składnia JS/Bash. Wcześniejsza regresja 812: 804 zaliczone, 5 błędów/niepowodzeń, 3 pominięte; pięć problemów poprawiono i ponownie sprawdzono celowo. Pełna regresja finalnego drzewa i zmienione scenariusze GitHub Actions na Ubuntu 26.04 nieuruchomione. Statusów odbioru 80 pozycji nie podniesiono. Kandydat, nie wydanie zweryfikowane; nie zmieniano instalacji ani zdalnego repozytorium.

### 1.1.5 - zmiany uzgodnione 2026-11-27

- Jeden przycisk LED w podglądzie i ustawieniach: stan potwierdzony odczytem z kamery, odświeżenie po poleceniu; nieznany stan wymaga ponownego odczytu. Baichuan sprawdza również alternatywną komendę stanu. Zachowano uprawnienia i audyt.
- Diagnoza talkback: unieważnienie starego cache, sprawdzanie głównego i dodatkowego RTSP, obsługa kierunku SDP na poziomie sesji; dla Reolink dodatkowa negocjacja natywnego Baichuan TalkAbility i IMA-ADPCM (8/16 kHz, mono). Zapisywany jest potwierdzony transport. Brak zgadywania według nazwy Lumus. Testy protokołu z symulowanym urządzeniem; fizyczne Lumus, Cloudflare i inne warianty firmware nadal wymagają odbioru.
- Zgodnie z decyzją użytkownika wyłączono detekcję paczki, przekroczenia linii, wtargnięcia i pozostawionego przedmiotu; brak nowych zdarzeń z tych mechanizmów, usunięte opcje i kolory oraz filtrowanie starych wpisów w archiwum i nakładkach. Historyczne rekordy i nieaktywne definicje reguł pozostają dla zgodności bazy i rollbacku do czasu obowiązującej retencji; zapis nagrań i wyszukiwanie ruchu w obszarze bez zmian. Pozostałe klasy i prostokąty ruchu zachowano. Żółty ruch #f8ed36, pomarańczowy pojazd #ff7900, turkusowy opisany jako tablica rejestracyjna; zdarzenie ANPR tylko po rzeczywistym odczycie numeru, bez numeru w samym znaczniku, z retencją powiązaną z archiwum.
- Weryfikacja: 55 testów celowanych (test_reolink_talk, test_talkback, test_camera_diagnosis_motion, test_camera_events, test_object_analytics, test_baichuan_control, test_local_analytics, test_local_objects, test_metadata_retention i 4 scenariusze test_web) zaliczonych; node --check, browser_smoke.js oraz rzeczywisty Chromium live_controls_browser.py (11 kamer i obie zmiany stanu LED) zaliczone. Nie wykonano pełnej regresji ani CI Ubuntu 26.04; nie podniesiono statusów odbioru K/C/N. Kandydat, nie zweryfikowane wydanie. Brak zmian zdalnego repozytorium i produkcji.

Decyzja użytkownika (27.11.2026, 1.1.6): wycofanie obsługi FTP i migracji; tylko RTSP. Punkty 24–27 zastąpiono wymaganiami braku FTP; zgodny rollback pozostaje. Ramki detekcji bez tekstu, przełącznik osobisty wspólny dla Live i Archiwum.

### 1.2.0 - decyzja użytkownika

Wyłącznie dane natywne kamer, żadnego lokalnego dekodowania dla detekcji AI, OCR, twarzy, tablic, ruchu i sabotażu, ani generowania zastępczych współrzędnych. W ustawieniach tylko potwierdzone możliwości; wyszukiwanie obszarowe wyłącznie na otrzymanych i zapisanych współrzędnych. Zastępuje wcześniejsze decyzje o lokalnym fallbacku i profilach twarzy (poz. 18, 19, 39, 40, 50). Zachować nagrywanie, retencję archiwum, niezależną diagnostykę dostępności i rollback.
