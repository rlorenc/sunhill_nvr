# Sunhill NVR 3.0.21 - aktualizacja polityki HA

Kandydat oparty na 3.0.20. Bez zmian schematu bazy i mechanizmów nagrywania, stagingu, sprzątania, rotacji, indeksacji, backupu i eksportu. Zmienione są obserwacje używane do alarmów oraz kolejka powiadomień; surowe błędy pozostają w logach i system_health.

## Instalacja z 3.0.20

```bash
sha256sum -c sunhill-nvr-3.0.21.sha256
tar -xzf sunhill-nvr-3.0.21.tar.gz
cd sunhill-nvr-3.0.21
bash install.sh --update
```

Automatyczny rollback i aktualizacja recovery z 3.0.20 pozostają aktywne. Odbiór natywny nadal otwarty; w razie nieudanej aktywacji zachować raport `health-3.0.21-*.json`.

## Powiadomienia

- Corrupt/audio: 3 różne kolejne zaobserwowane wadliwe segmenty aktualnej sesji, z kontrolą świeżości. Ponowny odczyt tego samego pliku nie zwiększa licznika. Nowy poprawny segment wygasza epizod corrupt. Stare sesje pozostają w diagnostyce, nie wywołują nowych alarmów.
- Process/publish/staging: nieprzerwany błąd przez 5 minut na podstawie świeżych obserwacji. Brak regularnych próbek nie stanowi dowodu ciągłej awarii.
- ONVIF: 3 kolejne obserwacje błędu; bramka i odczyt stanu usług: 2 potwierdzenia. Dotychczasowe progi stale, offline, service_down, dysku, rotacji i backupu pozostają.
- Planowane prace: znacznik w `/opt/sunhill-nvr/config/maintenance-notifications.json`, wyciszenie zarządzanych alertów podczas prac oraz przez 5 minut po nich. Przy nadal występującej awarii od nowa liczony jest wymagany próg (dla procesu/publikacji/stagingu może to oznaczać do około 10 minut od zakończenia prac). Nie zmienia alarmów dysku/rotacji/backupów. Starsza aplikacja przy ewentualnym rollbacku nie stosuje nowej polityki.
- Brak przypomnień o dostarczonym alarmie. Recovery tylko po zaakceptowaniu alarmu przez HTTP. Nadal ponawiane są nieudane wysyłki aktualnej awarii, a przy utracie odpowiedzi HTTP nie można zagwarantować dokładnie jednej dostawy. Ponowne włączenie HA lub zmiana adresu integracji może wysłać aktualne potwierdzone awarie.
- Przy pierwszym uruchomieniu nowej polityki usuwa się wyłącznie stare niekwalifikowane alarmy monitoringu z kolejki; nie usuwa się surowych stanów, nagrań ani kolejki backupu/dysku/rotacji.
- Jedno zdarzenie dla gotowych jednocześnie kamer o tym samym stanie. Przykład: `{"camera":"cam-192-168-1-11","state":"recording_corrupt","cameras":["cam-192-168-1-11","cam-192-168-1-12"]}`. Istniejąca automatyzacja czytająca tylko `camera` pokaże pierwszą kamerę. W razie potrzeby obsłużyć opcjonalne `cameras` po stronie HA. Zdarzenia z różnych fal wysyłki mogą pozostać osobne. Nie zmieniono automatyzacji HA.

## Kontrola

```bash
bash healthcheck.sh
```

Healthcheck nadal raportuje surowe błędy, nawet jeśli nie spełniają progu alarmu. Testy: 623 zaliczone, 110 pominiętych, 194 podtesty zaliczone (61,39 s); JavaScript 4/4; kompilacja Python, składnia Bash i macierz wymagań 80/80 poprawne. Dwa nowe obowiązkowe scenariusze InnoDB nie zostały uruchomione tutaj; nie przeprowadzono odbioru na docelowym Ubuntu ani HA. Nie testowano na produkcyjnym archiwum.
