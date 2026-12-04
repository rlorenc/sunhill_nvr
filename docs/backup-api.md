# API kopii zewnętrznych - 2.0.0

Home Assistant wybiera kamery, bezwzględny zakres czasu i cel. NVR wysyła oryginalne zamknięte MP4 bez transkodowania i bez lokalnych kopii filmu. Nie ma globalnego limitu przepustowości; niezależna usługa `sunhill-backup.service` wykonuje maksymalnie cztery transfery równolegle. Priorytet procesora i I/O jest niższy niż zwykłych procesów, ale rzeczywistej izolacji wydajności na sprzęcie produkcyjnym jeszcze nie zmierzono.

## Uruchomienie

Przed aktualizacją istniejącej instalacji: `sudo apt install python3-cryptography python3-paramiko`. Czysty instalator instaluje te zależności. W desktopowej administracji, Integracje / Kopia zewnętrzna, wygeneruj token. API wymaga HTTPS z zaufanym certyfikatem. Token ma prawo wysyłać nagrania wszystkich kamer do dopuszczalnych hostów; chronić jak hasło administratora. Nie umieszczać w logach, repozytorium lub adresie URL. Unieważnienie tokenu blokuje nowe wywołania, ale nie anuluje aktywnych zleceń. Można je anulować w administracji.

## Kontrakt

`POST /api/v1/backup`, `Authorization: Bearer TOKEN`, `Content-Type: application/json`:

```json
{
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

- `event_id`: 1-96 znaków ASCII, pierwszy znak litera, cyfra, `_` lub `-`, dalej również kropka. Ten sam identyfikator z identycznym znormalizowanym żądaniem zwraca dotychczasowe zadanie. Zmiana żądania przy tym samym identyfikatorze: 409.
- `cameras`: lista unikatowych liczbowych ID (maksymalnie 256) albo `"all"` (migawka włączonych kamer RTSP przy przyjęciu zlecenia).
- `start`, `end`: ISO8601 z offsetem lub Z; przedział [start,end), maksymalnie 24 h, koniec maksymalnie 24 h w przyszłości. Graniczne pliki wysyłane w całości. Nie są przycinane.
- `destination`: `protocol` (`ftp`, `ftps`, `sftp`), `host`, `username`, `password`, `directory`; opcjonalny port. FTP 21, FTPS `tls_mode: "explicit"` (domyślny, 21) albo `"implicit"` (990). FTPS weryfikuje zaufanie i nazwę certyfikatu, szyfruje kanał danych. SFTP port 22, obowiązkowy `host_key_fingerprint` w formacie OpenSSH SHA256 (43 znaki base64 bez paddingu po prefiksie). Odcisk zweryfikować niezależnie u administratora serwera. FTP przesyła hasło i materiał bez szyfrowania; tylko zaufana sieć. Tryb pasywny. Ścieżki bez `..`, znaków sterujących i ucieczki poza katalog. Adresy loopback/link-local i inne specjalne są odrzucane, prywatne LAN są dozwolone.

HTTP 202 zwraca `job_id`, `event_id`, `status`, `cameras`, `start`, `end` i metryki. `GET /api/v1/backup/{job_id}` zwraca stan i manifest po zakończeniu. `DELETE /api/v1/backup/{job_id}` anuluje aktywne zadanie; nie usuwa już wysłanych plików. 400 niepoprawne dane, 401 nieprawidłowy token, 403 brak HTTPS, 404 nieznane zadanie, 409 konflikt/pełna kolejka (64 aktywne), 503 chwilowa blokada rotacji (ponowić identyczne żądanie). Nie ma endpointu samodzielnego testu połączenia; test krótkim przedziałem nagrania. Wycofano tylko dedykowane `recordings-range` z 1.4.7; odtwarzanie i zwykły eksport pozostają.

## Kolejka i wynik

Stany: `queued`, `running`, `waiting`, `retrying`, `completed`, `incomplete`, `failed`, `cancelled`. Najnowsze dostępne segmenty są pierwsze w kolejce. Zlecenie obejmujące przyszłość dosyła kolejne opublikowane nagrania. Po końcu przedziału na brakujące publikacje czeka do max(120 s, 2 × długość segmentu + 60 s). Ponawianie do 24 h po późniejszym z momentów przyjęcia lub końca przedziału. Nieukończone pliki są chronione przed retencją do zakończenia, anulowania lub wygaśnięcia zlecenia, z wyjątkiem presji przestrzeni; przy progu awaryjnym zapisu + 1 GB transfer jest wstrzymywany i ochrona kolejki ustępuje nagrywaniu. Nie chroni przed fizyczną utratą NVR. W razie luki końcowy status `incomplete`, nie pozorny sukces. Jeśli cel jest nieosiągalny, manifest może istnieć tylko lokalnie.

Ścieżka: `{directory}/{event_id}-{job_id}/{oryginalna ścieżka względna MP4}`. Wysyłka do `.part`, sprawdzenie rozmiaru, zmiana nazwy na docelową. `manifest.json` zawiera przedział, pliki, SHA256 liczone podczas odczytu lokalnego oraz luki. Zwykła weryfikacja zdalna sprawdza długość pliku, nie pełny hash; odczyt zwrotny SHA256 jest używany przy konflikcie nazwy po niepewnym zatwierdzeniu. Konto docelowe potrzebuje prawa tworzenia katalogów, zapisu, stat, rename, a dla odzyskania konfliktu także odczytu. Nie wymaga kasowania zakończonych nagrań. Zewnętrzną retencję i ochronę przed usunięciem ustala serwer docelowy.

Poświadczenia zlecenia są zaszyfrowane Fernet w SQLite; plik klucza `data/backup-credentials.key` obok bazy ma prawa 0600. Chronić oba elementy, nie usuwać klucza podczas aktywnych zleceń. Po zakończeniu pole poświadczeń jest czyszczone; wcześniejsze kopie bazy/WAL mogą zachować szyfrogram. To nie jest bezpieczne kasowanie forensic ani ochrona przed przejęciem konta systemowego NVR.

## Home Assistant - przykład pełnej konfiguracji

`secrets.yaml` (uzupełnij prawdziwe dane i zabezpiecz plik):

```yaml
sunhill_backup_url: https://nvr.example.com/api/v1/backup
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
      {{ dict(event_id=event_id, cameras=cameras, start=start, end=end,
              destination=dict(protocol='sftp', host=host, port=22,
                               username=username, password=password,
                               directory=directory,
                               host_key_fingerprint=fingerprint)) | to_json }}
```

Przykład w `automations.yaml` (zamień encję centrali na faktyczną):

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

Powiadomienia korzystają z istniejącej konfiguracji wysyłania zdarzeń do HA (`sunhill_nvr`). Stany `backup_started`, `backup_retrying`, `backup_destination_unavailable`, `backup_completed`, `backup_incomplete`, `backup_failed`, `backup_cancelled`, dane `job_id`, `event_id`, `cameras`, `start`, `end`, `files`, `bytes`, `status`, `error`, `protocol`, `attempts`. Bez danych dostępowych. Ponowienia dostarczenia zdarzeń mogą tworzyć duplikaty. Przykład automatyzacji HA:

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
          pliki {{ trigger.event.data.files }}, bajty {{ trigger.event.data.bytes }}.
```

## Diagnostyka

`systemctl status sunhill-backup.service`, `journalctl -u sunhill-backup.service -n 100 --no-pager`. Stan w desktopowej administracji pokazuje liczbę zatwierdzonych plików/bajtów i przybliżony bieżący odczyt (nie pomiar potwierdzonego zdalnego transferu). Mobile bez nowych kontrolek i żądań. Niezależny monitoring dostępności NVR w HA nadal potrzebny.
