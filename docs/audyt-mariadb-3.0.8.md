# Audyt wzrostu MariaDB 3.0.8 (rewizja schematu 1)

Ocena na podstawie DDL i kodu, nie danych produkcyjnych. Użytkownik może wykonać `mariadb sunhill_nvr < scripts/database_audit.sql` w katalogu rozpakowanej paczki. Skrypt nie modyfikuje tabel ani konfiguracji, pokazuje rozmiary wszystkich 48 tabel, szacowaną liczność, kolejki i plany EXPLAIN. Wykonanie wymaga dostępu do lokalnego serwera. Statystyki InnoDB są przybliżone, a liczniki GLOBAL dotyczą całego serwera. Porównywać przyrosty przy podobnym obciążeniu i nie restartować liczników.

| Grupa | Tabele | Retencja/ryzyko |
|---|---|---|
| Wideo i indeks | recordings, recording_identity, recording_stream_info | Rotacja fizyczna i uzgadnianie indeksu; rekordy tożsamości i strumieni mają FK CASCADE. |
| Metadane historii | camera_metadata_history, camera_motion_history, event_markers | Dla danych natywnych retencja według pokrycia nagrań; zdarzenia HA, otwarte i niejednoznaczne chronione. Nowa kolejka retry w system_settings. |
| Rotacja i podgląd | rotation_history, rotation_preview_jobs | Historia do 10000 wpisów; zadania podglądu: czyszczenie starych zakończonych przy kolejnym żądaniu. |
| Sesje i logowanie | sessions, auth_attempts | Wygasłe sesje i stare próby są sprzątane podczas logowania; brak stałego harmonogramu przy braku logowań. |
| Backup | backup_jobs, backup_incidents, backup_segments, backup_attempts, backup_cameras, backup_files, backup_incident_cameras, backup_progress | Aktywne zadania ograniczone, retry/progress sprzątane w toku pracy/odzyskiwania. Trwałe manifesty, identyfikatory incydentów, idempotencja i powiązania z istniejącymi zdalnymi kopiami; bez ogólnej retencji zakończonych incydentów. Nie kasować automatycznie bez osobnego kontraktu. |
| Eksport | export_jobs, export_cancel_requests | Zadania i eksporty usuwane jawnie; sprzątanie tymczasowych plików nie jest ogólną retencją historii eksportu. |
| Audyt administracji | audit_log | Brak ogólnego limitu wieku. Przechowuje również tożsamości historycznych kamer. Nie usuwać arbitralnie. |
| Ochrona | protected_files | Jawne zarządzanie ochroną; brak automatycznego kasowania ochrony przez niezależny limit wieku. |
| Bieżące stany i konfiguracja kamer | cameras, camera_details, camera_diagnosis, camera_event_options, camera_event_status, camera_health, camera_metadata_latest, camera_metadata_options, camera_metadata_status, camera_motion_latest, camera_native_capabilities, stream_health | Dane bieżące per kamera (native_capabilities także per odcisk i rodzaj); FK kamer i aktualizacje. Sprawdzić rozmiar native_capabilities przy częstych zmianach sprzętu. |
| Użytkownicy i układ | users, camera_permissions, live_workspaces, saved_layouts, face_profiles, face_templates | Dane użytkowe, jawne zarządzanie; nie retencjonować bez decyzji. |
| Bieżący stan i kolejka | service_health, system_health, system_settings, pending_notifications | Aktualizacje stanu, ustawienia, kolejka dostarczenia HA; nie kasować niedostarczonych powiadomień. Stare intenty rotacji z innego dysku wymagają diagnostyki, nie upoważniają do usuwania danych. |
| Wewnętrzny stan | archive_recording_sequence, archive_scan_state, schema_revision, sunhill_runtime_locks | Stała liczba rekordów i niezbędne niezmienniki. |

## Współbieżność

`archive` nadal serializuje alokację identyfikatorów i generację pełnego skanu. `export`, `backup`, `authorization` chronią odpowiednie transakcje domenowe. Globalny flock chroni wyścig publikacji, rotacji, ochrony i operacji magazynu; `index-mutations` stabilizuje plan retencji. Nie usunięto żadnej z tych blokad. W 3.0.8 bez zmian w przyrostowym/skopowanym skanie nie zakłada się blokady zapisu ani nie aktualizuje generacji. Retencja metadanych zwalnia blokadę między intentami i ma budżet pracy sprawdzany pomiędzy partiami SQL. Zapytania o pokrycie korzystają z dwóch istniejących indeksów UTC; zakładają niezmiennik zapisu 0 < duration <= 86400 s w natywnym kodzie. Pełne uzgadnianie zachowuje pełny plan pokrycia. Nie zakłada się, że optymalizator MariaDB na produkcji wybierze dany indeks - do tego służy EXPLAIN.

## Niezmienione elementy

Brak nowych limitów plików, wieku danych, zmiany progu awaryjnego, DDL, automatycznego OPTIMIZE TABLE, puli połączeń lub liczby workerów backupu/eksportu. Usuwanie zakończonych backupów/eksportów i audytu wymaga określenia gwarancji historycznych oraz idempotencji. Globalne blokady należy dalej oceniać na podstawie pomiarów.
