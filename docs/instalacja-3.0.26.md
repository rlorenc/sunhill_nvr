# Sunhill NVR 3.0.26 - aktualizacja z 3.0.25

Kandydat dla instalacji 3.x z natywną MariaDB. Obowiązuje ten sam schemat. Przed aktualizacją sprawdź wynik GitHub Actions dla dokładnego commitu, wolne miejsce na kopię bazy i odtworzenie na odizolowanej maszynie. Zaplanuj przerwę w nagrywaniu. Zachowaj kopię konfiguracji oraz klucz backupu. Nie kasuj katalogu staging.

Umieść archiwum i sumę kontrolną w tym samym katalogu. Jako root wykonaj poniższe polecenia.

```bash
sha256sum -c sunhill-nvr-3.0.26.sha256 &&
tar -xzf sunhill-nvr-3.0.26.tar.gz &&
cd sunhill-nvr-3.0.26 &&
bash install.sh --update
```

Po aktualizacji sprawdź wersję w aplikacji, przyrost nagrań i wynik polecenia `bash healthcheck.sh`. W sekcji Administracja / Ochrona nagrań sprawdź aktywne rezerwacje i starsze nieudane zlecenia. Po wyczerpaniu prób wysyłki materiał bez potwierdzonej kopii pozostaje chroniony bezterminowo. Zwolnienie wskazanej ochrony pozostawia plik na dysku i zachowuje pozostałe blokady. Kolejny cykl retencji może usunąć materiał pozbawiony ostatniej ochrony.

W laboratorium wyślij dwa różne zdarzenia na ten sam zakres i ponów jedno żądanie bez zmian. Powinny powstać dwa identyfikatory zleceń. Sprawdź przedłużenie pauzy tylko przez nowe zdarzenie, zwolnienie jednej blokady, liczbę pozostałych i odtwarzanie. Nie wywołuj krytycznego zapełnienia na dysku produkcyjnym.

```bash
journalctl -u sunhill-web.service -u sunhill-retention.service -u sunhill-backup.service --since "30 minutes ago" --no-pager
```

W HA nasłuchuj zdarzenia `sunhill_nvr`. Przy braku miejsca do bezpiecznego odzyskania szukaj `rotation_blocked` z `severity=critical`. Sprawdź cel kopii i przywróć zapas miejsca na dysku. Sama pauza po alarmie nie sygnalizuje awarii. Po przerwie w działaniu HA usługa wznawia dostarczanie oczekujących komunikatów. Nie trzeba zmieniać sposobu zlecania kopii.
