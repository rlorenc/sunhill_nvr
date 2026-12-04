# Montaż wielokamerowy (desktop)

1. W archiwum wielu kamer wybierz kamery i czas. Kliknij Przygotuj.
2. Rozwiń Montaż wielokamerowy. Wybierz kamerę początkową, ustaw pozycję wspólnego zegara i kliknij Ustaw początek.
3. Odtwarzaj lub przewijaj. Pod odpowiednią kamerą kliknij Przełącz montaż w chwili przejścia. Kolejne przełączenia muszą być po poprzednim. Możesz powrócić do wcześniej wybranej kamery.
4. W odpowiedniej chwili kliknij Ustaw koniec. Na liście możesz zmienić kamerę, sekundę przełączenia liczoną od początku lub usunąć cięcie. Kliknięcie części kolorowej osi ustawia odtwarzanie na jej początku.
5. Podgląd montażu sprawdza pokrycie i pokazuje kolejno wybrane kafelki istniejącego odtwarzacza. Nie tworzy MP4 i nie jest klatkowo dokładnym renderem; wspólny zegar ma krok 500 ms. Zakończ podgląd wraca do wszystkich kamer.
6. Eksportuj MP4 dodaje zadanie do istniejącej kolejki. Sprawdź stan, następnie Pobierz MP4; zadanie jest również dostępne w Ustawieniach / eksportach. Szkic montażu jest w pamięci widoku i znika po przygotowaniu nowego widoku lub opuszczeniu archiwum. Zadanie pozostaje w kolejce.

Przykład: Drzwi 13:29:00–13:29:50, Salon 13:29:50–13:31:00. Wynik ma 120 s. Przedziały są półotwarte, bez podwójnego odtwarzania wspólnej sekundy. Ręczna zmiana granicy dotyczy obu sąsiadujących części. Nie ma funkcji powtarzania sekundy ani efektów. Brak materiału w dowolnym przedziale blokuje eksport; skróć zakres albo zmień kamerę. Weryfikacja indeksowa nie gwarantuje obecności wszystkich klatek, rzeczywiste pliki sprawdza worker.

MP4 H.264/AAC 1080p 25 fps, dopasowanie proporcji z czarnymi pasami, dźwięk aktualnie wybranej kamery albo cisza. OSD źródła pozostaje. Brak dodatkowego nakładania ramek AI lub nazw. Montaż pracuje w kolejce eksportu, w partiach do 4 wejść z nice 10 i ograniczeniem wątków, przy istniejących kontrolach miejsca i blokadach. Oryginalne nagrania nie są modyfikowane. Długi eksport może obciążyć dysk i odroczyć rotację; nie jest to gwarancja braku wpływu na zapis. W przypadku błędu nie publikujemy częściowego wyniku.

API (sesja i CSRF jak pozostałe endpointy POST): `/api/montage/preview` oraz `/api/montage/jobs` przyjmują `{"montage":[{"camera_id":1,"start":"2026-12-03T12:29:00Z","end":"2026-12-03T12:29:50Z"},{"camera_id":2,"start":"2026-12-03T12:29:50Z","end":"2026-12-03T12:31:00Z"}]}`. Limit: 100 przedziałów, maksymalnie 24 h, styczne czasy z offsetem. Uprawnienie pobierania każdej kamery jest wymagane. Wcześniejsza wersja nie obsługuje montażu z camera_id=0. Nie jest to nowy typ kamery. Mobile bez funkcji montażu i bez nowych wywołań montażu.
