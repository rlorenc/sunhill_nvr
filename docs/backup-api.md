# API kopii zewnętrznych - 3.0.26

Home Assistant wybiera kamery, bezwzględny zakres czasu i cel. NVR wysyła oryginalne zamknięte MP4 bez transkodowania i bez lokalnych kopii filmu. Nie ma globalnego limitu przepustowości; niezależna usługa `sunhill-backup.service` wykonuje maksymalnie cztery transfery równolegle. Nagrywanie ma wyższe wagi CPU i I/O niż backup, a backup wyższe niż eksport i retencja. Rzeczywistej izolacji wydajności na sprzęcie produkcyjnym jeszcze nie zmierzono.

## Uruchomienie

Przed aktualizacją istniejącej instalacji: `sudo apt install python3-cryptography python3-paramiko`. Czysty instalator instaluje te zależności. W desktopowej administracji, Integracje / Kopia zewnętrzna, wygeneruj token. API akceptuje HTTP LAN i HTTPS. HTTP nie szyfruje tokenu ani poświadczeń przesyłanych przez HA; używaj tylko zaufanego LAN. HTTPS z zaufanym certyfikatem pozostaje zalecany poza izolowaną siecią. Token ma prawo wysyłać nagrania wszystkich kamer do dopuszczalnych hostów; chronić jak hasło administratora. Nie umieszczać w logach, repozytorium lub adresie URL. Unieważnienie tokenu blokuje nowe wywołania, ale nie anuluje aktywnych zleceń. Stan i anulowanie zleceń są dostępne przez API Bearer; panel umożliwia też zwolnienie wybranego zabezpieczenia.

## Kontrakt

`POST /api/v1/backup`, `Authorization: Bearer TOKEN`, `Content-Type: application/json`:

```json
{
  "incident_id": "incident-20261204-115500",
  "event_id": "alarm-20261204-120000",
  "cameras": [1, 3, 5],
  "start": "2026-12-04T11:55:00+01:00",
  "end": "2026-12-04T12:15:00+01:00",
  "destination": {
    "protocol": "sftp",
    "host": "backup.example.com",
    "port": 22,
    "username": "sunhill",
    "password": "REPLACE",
    "directory": "/alarm",
    "host_key_fingerprint": "SHA256:REPLACE_WITH_VERIFIED_OPENSSH_FINGERPRINT"
  }
}
```

- `incident_id`: wspólny identyfikator całego incydentu, takie same ograniczenia składni jak `event_id`. HA nadaje go raz na incydent i przekazuje ten sam we wszystkich związanych z nim żądaniach. Jeśli pominięty, używany jest `event_id` (kompatybilność ze starymi klientami). NVR nie rozpoznaje sam początku/końca incydentu.
- `event_id`: 1-96 znaków ASCII, pierwszy znak litera, cyfra, `_` lub `-`, dalej również kropka. Ten sam identyfikator z identycznym znormalizowanym żądaniem zwraca dotychczasowe zadanie. Zmiana żądania przy tym samym identyfikatorze: 409.
- `cameras`: lista unikatowych liczbowych ID (maksymalnie 256) albo `"all"` (migawka włączonych kamer RTSP przy przyjęciu zlecenia).
- `start`, `end`: ISO8601 z offsetem lub Z; przedział [start,end), maksymalnie 24 h, koniec maksymalnie 24 h w przyszłości. Graniczne pliki wysyłane w całości. Nie są przycinane.
- `destination`: `protocol` (`ftp`, `ftps`, `sftp`), `host`, `username`, `password`, `directory`; opcjonalny port. FTP 21, FTPS `tls_mode: "explicit"` (domyślny, 21) albo `"implicit"` (990). FTPS weryfikuje zaufanie i nazwę certyfikatu, szyfruje kanał danych. SFTP port 22, obowiązkowy `host_key_fingerprint` w formacie OpenSSH SHA256 (43 znaki base64 bez paddingu po prefiksie). Odcisk zweryfikować niezależnie u administratora serwera. FTP przesyła hasło i materiał bez szyfrowania; tylko zaufana sieć. Tryb pasywny. Ścieżki bez `..`, znaków sterujących i ucieczki poza katalog. Adresy loopback/link-local i inne specjalne są odrzucane, prywatne LAN są dozwolone.

HTTP 202 zwraca `job_id`, `incident_id`, `event_id`, `status`, `cameras`, `start`, `end` i metryki. `files`/`bytes` oznaczają zabezpieczone pliki i ich łączny rozmiar (także współdzielone), `reused_files`/`reused_bytes` oznaczają tę część pokrycia, którą wykorzystano z rejestru innych zadań, bez nowej wysyłki. Nie są licznikami ruchu sieciowego. `GET /api/v1/backup/{job_id}` zwraca stan i manifest po zakończeniu. `DELETE /api/v1/backup/{job_id}` anuluje aktywne zadanie; nie usuwa już wysłanych plików. 400 niepoprawne dane, 401 nieprawidłowy token, 404 nieznane zadanie, 409 konflikt/pełna kolejka (64 aktywne), 503 prace serwisowe lub przekroczenie limitu oczekiwania na kończące się usunięcie (ponowić identyczne żądanie). Nie ma endpointu samodzielnego testu połączenia; test krótkim przedziałem nagrania. Wycofano tylko dedykowane `recordings-range` z 1.4.7; odtwarzanie i zwykły eksport pozostają.

## Kolejka i wynik

Stany: `queued`, `running`, `waiting`, `retrying`, `completed`, `incomplete`, `failed`, `cancelled`. Najnowsze dostępne segmenty są pierwsze w kolejce. Zlecenie obejmujące przyszłość dosyła kolejne opublikowane nagrania. Po końcu przedziału na brakujące publikacje czeka do max(120 s, 2 × długość segmentu + 60 s). Ponawianie do 24 h po późniejszym z momentów przyjęcia lub końca przedziału. Po upływie tego terminu stan failed lub incomplete nie wyłącza ochrony niepotwierdzonych segmentów. Anulowanie przez API dotyczy aktywnego zlecenia. Nie chroni przed fizyczną utratą NVR. Końcowy status wynika z reguł kompletności opisanych poniżej. Jeśli cel jest nieosiągalny, manifest może istnieć tylko lokalnie.

### Ocena kompletności od 2.0.8

Dla każdej wymaganej kamery osobno: obliczana jest suma unikalnych przedziałów pokrytych przez potwierdzone segmenty, przyciętych do żądanego zakresu. `completed` wymaga pokrytego początku i końca, co najmniej jednego pokrywającego nagrania, każdej luki wewnętrznej nie większej niż 3 s i sumy luk nie większej niż 1% zakresu danej kamery. Oba limity są włączne; dla 240 s łączny limit wynosi 2,4 s. Porównania są wykonywane w całkowitych mikrosekundach. Brak kamery, luka brzegowa lub przekroczenie limitu oznacza `incomplete`, nawet jeśli średnie pokrycie całego zlecenia przekracza 99%. Nierozwiązana próba transferu blokuje sukces niezależnie od pokrycia; jeśli źródło zniknęło, ponawianie/odzyskiwanie trwa do pierwotnego terminu, następnie `failed`. Wcześniej potwierdzony i dołączony przez deduplikację plik rozwiązuje odpowiadający mu wpis retry. Publikacja manifestu nadal musi się udać przed stanem końcowym. Nie zmieniamy okresu oczekiwania na brakujące segmenty, nie pomijamy żadnych plików.

`gaps` zachowuje wszystkie przedziały z mikrosekundami, także tolerowane. `coverage` jest listą statystyk per kamera: `camera_id`, `requested_seconds`, `covered_seconds`, `coverage_percent`, `gap_count`, `total_gap_seconds`, `max_gap_seconds`, `gap_tolerance_seconds`, `total_gap_tolerance_percent`, `total_gap_tolerance_seconds`, `leading_gap_seconds`, `trailing_gap_seconds`, `within_tolerance`, `complete`, `unresolved_transfer_count`. `within_tolerance` dotyczy oceny czasu, `complete` uwzględnia też nierozwiązane próby dla tej kamery. `unresolved_transfers` to lista względnych ścieżek nierozwiązanych prób (również przy braku możliwości przypisania do kamery sukces jest blokowany). Nie zaokrąglamy pokrycia do 100%; procent ma charakter diagnostyczny, a nie decyzyjny. Nie ma gwarancji rzeczywistej ciągłości klatek, ani możliwości rozpoznania krótkiego segmentu nigdy niezarejestrowanego w indeksie na podstawie samych przedziałów. Historyczne manifesty i statusy terminalne pozostają niezmienione. Bez migracji MariaDB, ustawień WWW i nowych stanów HA.

### Deduplikacja w obrębie incydentu (migracja 18)

- Klucz unikatowy `backup_segments`: `(incident_id, destination_key, segment_id)`. `destination_key` uwzględnia protokół, host (bez rozróżnienia wielkości liter), port, konto, katalog oraz tryb TLS lub przypięty klucz SSH; nie uwzględnia hasła. Różne konfiguracje nadal mają osobne klucze, a od layoutu 2 fizyczna tożsamość nagrania pod aliasem może być potwierdzona przez rozmiar i SHA256; NVR nie zgaduje, czy wskazują ten sam fizyczny dysk. `segment_id` identyfikuje wersję oryginału na podstawie kamery, ID indeksu, ścieżki, rozmiaru, mtime i dostępnej tożsamości fizycznego pliku; podmiana pliku nie dziedziczy starego potwierdzenia.
- `pending` / `uploading` / `completed`. Każdy worker przed transferem wykonuje atomowe `BEGIN IMMEDIATE`. Gdy segment jest już zatwierdzony, nie otwiera ponownie oryginału; dopisuje referencję do zadania. Gdy inny worker go wysyła, kolejny nie przejmuje rezerwacji i czeka. Rezerwację można odzyskać po zakończeniu/przerwaniu procesu wyłącznie pod dotychczasową blokadą jedynego procesu backup. Planista nadal realizuje jedną partię jednego zlecenia naraz, do czterech równoległych transferów w partii; rejestr jest bezpieczny również przy konkurujących wywołaniach z różnych zadań.
- Rejestr zachowuje pełny zakres pokrycia segmentu, a manifest zdarzenia przycina tylko metadane czasu do swojego zakresu. Dzięki temu późniejsze zdarzenie może wykorzystać zatwierdzony plik nawet po lokalnej rotacji. Anulowanie jednego zlecenia nie usuwa wspólnego obiektu; jeżeli inne aktywne zlecenie potrzebuje go, bieżący transfer może się zakończyć. W razie błędu rezerwacja wraca do `pending`, a inne zlecenie może ją przejąć. Dotychczasowa ochrona przed retencją i jej awaryjne ustąpienie zapisowi pozostają.
- Od migracji 19 nowe incydenty używają layoutu 2: `{directory}/{incident_id}/{camera_id}_{camera_name}/{filename}.mp4`. `camera_id` ma min. dwie cyfry, nazwa kamery jest transliterowana do ASCII i bezpiecznie normalizowana; przypisanie jest trwałe w obrębie incydentu. Oryginalny basename MP4 zachowuje offset czasowy, a w przypadku rzeczywistej kolizji otrzymuje sufiks z segment_id (8, 16, 32, 64 znaki). Zatwierdzony `remote_path` jest jedynym źródłem ścieżki także przy retry. Przed STOR/putfo ścieżka zostaje trwale zatwierdzona; przed rename zapisywany jest oczekiwany SHA256. Wewnętrzne identyfikatory nie występują w normalnym drzewie WWW.
- Incydenty zarejestrowane przed migracją 19 zachowują layout 1: `{directory}/{incident_id}/segments/{destination_key}/{segment_id}/{oryginalna ścieżka względna MP4}`. Historyczne zlecenia sprzed migracji 18 bez destination_key zachowują pierwotne ścieżki `event_id-job_id`. Nie przenosimy istniejących kopii ani nie zmieniamy historycznych manifestów. Migracja działa transakcyjnie, bez dostępu do serwera zewnętrznego.
- Manifest: `{directory}/{incident_id}/events/{event_id}-{job_id}/manifest.json` (historyczne zlecenia bez destination_key zachowują stary format). Zawiera `incident_id`, `event_id`, `job_id`, `camera_id`, `segment_id`, `remote_path` i `reused` dla pliku oraz wszystkie dotychczasowe dane diagnostyczne. Odwołanie jest ścieżką względem przestrzeni serwera (katalog logowania dla ścieżki względnej), nie względem katalogu manifestu. Bez `incident_id` domyślnie incydent = zdarzenie.
- Przykład layoutu 2, po stronie WWW: `20261208_093612/02_Brama/20261208T093331+0100.mp4`, `20261208_093612/05_Drzwi_wejsciowe/20261208T093329+0100.mp4`, `20261208_093612/events/.../manifest.json`. HA może nadal tworzyć `.htaccess` z `Options +Indexes`; NVR go nie czyta, nie tworzy i nie nadpisuje. Chronologia według nazwy ma wyjątek przy zmianie czasu letniego na zimowy; offset i manifest zachowują jednoznaczny czas.
- Blokada rodziny kolidujących nazw obejmuje aliasy konfiguracji w jednym NVR; nie blokuje czterech równoległych transferów niezależnych nazw. Ostateczne ścieżki są unikatowe w MariaDB dla incydentu i destination_key. Alias może ponownie wykorzystać potwierdzony plik (w tym wcześniej sufiksowany) po sprawdzeniu rozmiaru i SHA256 na swoim połączeniu, również gdy lokalny plik uległ rotacji. Odrębny cel bez pliku nie dziedziczy sufiksu po innym celu. Przy niejednoznacznej aktywnej rezerwacji innego celu zlecenie może poczekać na rozstrzygnięcie zamiast ryzykować kolizję. Jeśli w trakcie retry inny zapis zajmie już zatwierdzoną ścieżkę, NVR nie zmieni jej ani nie nadpisze istniejącej zawartości.
- Po utracie potwierdzenia zdalnej publikacji kolejne podejście sprawdza istniejący plik końcowy przez rozmiar i porównanie SHA256 z lokalnym oryginałem lub, w layout 2 po rotacji, z oczekiwanym SHA256 zapisanym przed publikacją, bez drugiego uploadu gdy weryfikacja się powiedzie. Jeśli final nie istnieje, niedokończona wysyłka jest ponawiana. Nie ma gwarancji dokładnie jednokrotnego przesłania każdego bajtu w razie awarii sieci lub niejednoznacznych odpowiedzi serwera. Zatwierdzony rejestr nie sonduje ponownie zdalnego pliku przed każdym ponownym użyciem: zewnętrzna retencja/usunięcie lub zmiana hosta/konta pod tą samą nazwą nie są wykrywane; utrzymywać zdalne pliki przez cały okres incydentu. Utrata/rollback bazy może utracić wiedzę o transferze. Rejestr nie jest czyszczony wraz z lokalnymi nagraniami.

 Wysyłka do `.part`, sprawdzenie rozmiaru, zmiana nazwy na docelową. `manifest.json` zawiera przedział, pliki, SHA256 liczone podczas odczytu lokalnego oraz luki. Zwykła weryfikacja zdalna sprawdza długość pliku, nie pełny hash; odczyt zwrotny SHA256 jest używany przy konflikcie nazwy lub odzyskiwaniu niepewnego zatwierdzenia. Konto docelowe potrzebuje prawa tworzenia katalogów, zapisu, stat, rename, odczytu oraz wiarygodnego listowania (FTP/FTPS: MLSD lub NLST, gdy SIZE nie znajduje pliku). Kod 550 nie jest sam w sobie dowodem nieistnienia. FTP/FTPS sprawdza final przed STOR i bezpośrednio przed rename, lecz standard protokołu nie zapewnia atomowego zakazu nadpisania przez niezależny proces. Jeśli inni klienci mogą zapisywać MP4 w tych samych katalogach, administrator serwera powinien zapewnić nienadpisujący rename. SFTP dla MP4 używa standardowego rename, nie nadpisującego posix_rename. Nie używać konta, które ukrywa pliki przed stat/listingiem. Nie wymaga kasowania zakończonych nagrań. Zewnętrzną retencję i ochronę przed usunięciem ustala serwer docelowy.

Poświadczenia zlecenia są zaszyfrowane Fernet w MariaDB; plik klucza `data/backup-credentials.key` w katalogu stanu ma prawa 0600. Chronić oba elementy, nie usuwać klucza podczas aktywnych zleceń. Po zakończeniu pole poświadczeń jest czyszczone; wcześniejsze kopie bazy/WAL mogą zachować szyfrogram. To nie jest bezpieczne kasowanie forensic ani ochrona przed przejęciem konta systemowego NVR.

## Home Assistant - przykład pełnej konfiguracji

`secrets.yaml` (uzupełnij prawdziwe dane i zabezpiecz plik):

```yaml
sunhill_backup_url: http://192.168.1.50/api/v1/backup  # przykład LAN; HTTPS także działa
sunhill_backup_authorization: "Bearer REPLACE_WITH_NVR_TOKEN"
sunhill_backup_host: backup.example.com
sunhill_backup_username: sunhill
sunhill_backup_password: REPLACE
sunhill_backup_fingerprint: "SHA256:REPLACE"
```

`configuration.yaml` (połącz z istniejącą sekcją `rest_command`):

```yaml
rest_command:
  sunhill_backup:
    url: !secret sunhill_backup_url
    method: POST
    headers:
      Authorization: !secret sunhill_backup_authorization
    content_type: application/json
    timeout: 15
    verify_ssl: true
    payload: >-
      {{ dict(incident_id=incident_id | default(event_id), event_id=event_id, cameras=cameras, start=start, end=end,
              destination=dict(protocol='sftp', host=host, port=22,
                               username=username, password=password,
                               directory=directory,
                               host_key_fingerprint=fingerprint)) | to_json }}
```

Przykład w `automations.yaml` (zamień encję centrali na faktyczną). Poniższe jedno zdarzenie uruchamia własny incydent; aby grupować wiele zdarzeń, HA musi utworzyć trwały identyfikator przy początku incydentu (np. w helperze `input_text`) i ponownie używać go we wszystkich automatyzacjach tego incydentu. Nie generować nowego `incident_id` przy każdym kolejnym zdarzeniu.

```yaml
- id: sunhill_alarm_backup
  alias: Sunhill NVR - kopia alarmowa
  mode: queued
  max: 10
  trace:
    stored_traces: 0
  triggers:
    - trigger: state
      entity_id: alarm_control_panel.ZASTAP_ENCJE
      to: triggered
  actions:
    - variables:
        event_id: "alarm-{{ trigger.to_state.context.id }}"
        start: "{{ (trigger.to_state.last_changed - timedelta(minutes=5)).isoformat() }}"
        end: "{{ (trigger.to_state.last_changed + timedelta(minutes=15)).isoformat() }}"
    - repeat:
        count: 3
        sequence:
          - action: rest_command.sunhill_backup
            data:
              incident_id: "{{ event_id }}"
              event_id: "{{ event_id }}"
              cameras: all
              start: "{{ start }}"
              end: "{{ end }}"
              host: !secret sunhill_backup_host
              username: !secret sunhill_backup_username
              password: !secret sunhill_backup_password
              directory: /alarm
              fingerprint: !secret sunhill_backup_fingerprint
            response_variable: backup_response
            continue_on_error: true
          - if:
              - condition: template
                value_template: "{{ backup_response is defined and backup_response.status == 202 }}"
            then:
              - stop: Zlecenie przyjęte
          - delay: "00:00:02"
    - action: persistent_notification.create
      data:
        title: Sunhill NVR
        message: Nie potwierdzono przyjęcia zlecenia kopii alarmowej.
```

Przykład HA jest szablonem integracji, nie został uruchomiony na instalacji użytkownika. Nie włączaj debugowania treści żądań; `stored_traces: 0` ogranicza ekspozycję danych w śladach automatyzacji. Nie wyłączać weryfikacji TLS. Zlecenie po 202 jest niezależne od HA.

Powiadomienia korzystają z istniejącej konfiguracji wysyłania zdarzeń do HA (`sunhill_nvr`). Stany `backup_started`, `backup_retrying`, `backup_destination_unavailable`, `backup_completed`, `backup_incomplete`, `backup_failed`, `backup_cancelled`, dane `job_id`, `incident_id`, `event_id`, `cameras`, `start`, `end`, `files`, `bytes`, `reused_files`, `reused_bytes`, `status`, `error`, `protocol`, `attempts`. Bez danych dostępowych. Ponowienia dostarczenia zdarzeń mogą tworzyć duplikaty. Przykład automatyzacji HA:

```yaml
- id: sunhill_backup_notifications
  alias: Sunhill NVR - wynik kopii
  mode: queued
  triggers:
    - trigger: event
      event_type: sunhill_nvr
  conditions:
    - condition: template
      value_template: >-
        {{ trigger.event.data.state in ['backup_completed', 'backup_incomplete',
           'backup_failed', 'backup_destination_unavailable', 'backup_cancelled'] }}
  actions:
    - action: persistent_notification.create
      data:
        title: Sunhill NVR - kopia zewnętrzna
        message: >-
          {{ trigger.event.data.state }}: {{ trigger.event.data.event_id }};
          incydent {{ trigger.event.data.incident_id | default(trigger.event.data.event_id) }};
          pliki {{ trigger.event.data.files }}, współdzielone {{ trigger.event.data.reused_files | default(0) }}, bajty {{ trigger.event.data.bytes }}.
```

## Diagnostyka

`systemctl status sunhill-backup.service`, `journalctl -u sunhill-backup.service -n 100 --no-pager`. GET statusu z Bearer pokazuje liczbę zatwierdzonych plików/bajtów i przybliżony bieżący odczyt (nie pomiar potwierdzonego zdalnego transferu). Panel nie odpytuje już historii zleceń. Mobile bez nowych kontrolek i żądań. Niezależny monitoring dostępności NVR w HA nadal potrzebny.

## Pierwszeństwo alarmu i ochrona

POST nie czeka na skanowanie ani rekonsyliację. Współdzielone blokady obok archive.lock sygnalizują oczekujących oraz oddzielają zatwierdzanie od ostatniego sprawdzenia i unlink. Retencja ustępuje bez oczekiwania. Alarm czeka do 1,5 s na tę sekcję. Usunięcia już ukończonego przed przyjęciem alarmu nie można odwrócić. Transakcja zlecenia zapisuje również zakresy i termin w system_settings. Dopiero po COMMIT API zwraca 202. Nowe zdarzenie ustawia 300 s pauzy, identyczne ponowienie nie zmienia terminu. W obrębie jednego startu systemu obowiązuje CLOCK_BOOTTIME. Przy zmianie identyfikatora startu retencja jednorazowo przelicza pozostały czas według UTC z limitem 300 s.

Podczas pauzy próg awaryjny zapisu powiększa się o większą z wartości 1 GB i dwukrotnego oszacowanego przyrostu na cykl, najwyżej do zwykłego celu. Odzysk dotyczy najstarszych zamkniętych, niechronionych plików. Przy wyczerpaniu możliwości HA otrzymuje sunhill_nvr z camera=rotation, state=rotation_blocked, severity=critical, reason=no_safe_space i free_bytes. Powrót do stanu poprawnego sygnalizuje rotation_ok. Dla każdej pary źródło i kamera kolejka wysyła najstarszy kwalifikujący się wpis w rundzie, sprawdza aktualność po HTTP i zostawia niepotwierdzony wpis do ponowienia.

Administracja / Ochrona nagrań pokazuje ścieżki, wielkości, zlecenia i współistniejące blokady. GET /api/admin/protections obsługuje kind=all, manual, backup lub export oraz before z next_cursor. Widok domyślny łączy alarmy i ręczne zabezpieczenia oraz pokazuje podsumowanie eksportów. POST z recording_id i ref wymaga sesji administratora, właściwego Origin i CSRF. Zmiana wersji powoduje 409. Zwolnienie jednej ochrony jest rejestrowane w audit_log. Nie usuwa MP4 ani nie zatrzymuje transferu. Do zwolnienia pliku z rezerwacji eksportu konieczne jest zakończenie eksportu. Starsze wpisy failed i incomplete również chronią istniejący materiał bez potwierdzenia tożsamości segmentu. Nie powstają dodatkowe kopie lokalne.
