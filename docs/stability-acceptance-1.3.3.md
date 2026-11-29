# Odbiór stabilności 1.3.3 na maszynie docelowej

Lokalne testy automatyczne nie zastępują pracy rzeczywistej instalacji przez 24 h, 72 h i 7 dni. Poniższy scenariusz nie uruchamia automatycznie żadnej usługi ani destrukcyjnej operacji. Wykonać po instalacji dokładnego kandydata, najpierw na izolowanej maszynie z kopią konfiguracji i bez produkcyjnego archiwum.

## Weryfikacja przed testem

- Ustalić liczbę aktywnych kamer, profili, typy kodeków, czas segmentu, pojemność i rezerwę dysku, wersję Ubuntu i go2rtc, ustawienia integracji oraz wersję Sunhill. Zapisać pomiary bazowe 1.2.1/1.3.2 na tym samym sprzęcie, z tą samą liczbą klientów.
- Na VM wykonać istniejące scenariusze `tests/ubuntu_install_smoke.sh` i `tests/ubuntu_default_resume_smoke.sh clean` oraz zadania CI Ubuntu 26.04. Weryfikować odtwarzanie rzeczywistych strumieni, mikrofon, uprawnienia i odzyskanie po przerwaniu aktualizacji. Nie uruchamiać tych scenariuszy na produkcji.
- Osobno sprawdzić upgrade 1.3.2 -> 1.3.3, rollback -> 1.3.2 i powrót do 1.3.3, również z kontrolowanym przerwaniem przed/po aktywacji na VM. Zweryfikować integralność bazy i niezmienność nagrań; rollback cofa aktywną bazę, więc późniejsze zmiany ustawień mogą zniknąć.

## Próbkowanie bez modyfikacji aplikacji

Na hoście, z uprawnieniami do odczytu, zbierać co 5 minut przez 7 dni, oznaczając punkty 24 h, 72 h i 168 h. Przykładowa pojedyncza próbka (nie zawiera parametrów procesów ani haseł):

```sh
date -u +%FT%TZ
systemctl show sunhill-recorder.service sunhill-web.service sunhill-live-proxy.service sunhill-go2rtc.service sunhill-index.service -p Id -p ActiveState -p NRestarts -p MemoryCurrent -p CPUUsageNSec -p TasksCurrent
ps -u sunhill -o pid,ppid,comm,etime,pcpu,rss --no-headers
df -P /home/store/kamery
```

Dopasować ostatnią ścieżkę do `archive` z konfiguracji. CPUUsageNSec jest licznikiem narastającym, nie procentem; porównywać przyrosty do czasu próbki, z uwzględnieniem restartów. RSS poszczególnych procesów może liczyć pamięć współdzieloną wielokrotnie. Nie zapisywać pełnych linii poleceń, adresów RTSP z hasłami ani zawartości konfiguracji.

Z panelu per kamera zapisywać stan REC, najnowszy zakończony segment, przerwy, bitrate, FPS, rozdzielczość, czasy startu i liczbę reconnectów. Sprawdzić logi usług bez publikowania sekretów. Nie interpretować klatek opuszczonych przez przeglądarkę jako strat RTP. Próbkowanie stanu nie dowodzi braku krótkich luk, więc dodatkowo sprawdzić pokrycie archiwum na osi czasu i realne odtwarzanie.

## Kryteria

- Brak nieuzasadnionego narastania liczby procesów, połączeń, pamięci oraz zajętości dysku poza przewidywaną retencją. Jeden stały proces FFmpeg recorder na nagrywającą kamerę; sondy i eksporty mogą być okresowe. Brak procesów lokalnego AI.
- Wszystkie aktywne kamery po planowanym restarcie i awarii odzyskują zapis i podgląd bez ręcznej interwencji. Luki rzeczywiste są jawnie oznaczone. Odłączenie montowania oraz brak miejsca testować wyłącznie na izolowanym archiwum; chronione segmenty muszą przetrwać rotację.
- Chromium i Safari na docelowych urządzeniach: Live main/sub, 11 kamer, resize, zoom, dźwięk, ramki natywne, odtwarzanie przez granicę segmentu i dnia. Czas startu 1–3 s jest celem dla sprawnej sieci, nie gwarancją dla buforowanego substreamu; zmierzyć osobno.
- Weryfikacja uprawnień na dwóch kontach, odbioru natywnych metadanych wszystkich modeli, Home Assistant i rzeczywistego tunelu. Nie oznaczać testów niewykonanych jako zaliczone.
