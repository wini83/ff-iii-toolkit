# Wyciąg PDF Alior — reguły korekt i zapis

Propozycje wynikają z [porównania operacji](alior-statement-matching.md). Zwykła korekta dotyczy jednego wpisu z PDF i jednej transakcji w Firefly. W grupie **Group counts agree** można wskazać konkretne pary ręcznie. Aplikacja wylicza dla nich zwykłe propozycje, a przed zapisem ponownie sprawdza aktualność pary. Zwykłe korekty pomijają wpisy typu `transfer` w Firefly oraz transakcje z tagiem `do-usuniecia`.

## Co aplikacja może zaproponować

| Korekta | Reguła |
| --- | --- |
| Uzupełnij BLIK | Jeśli jest wystarczający dowód zgodności, aplikacja może uzupełnić opis, dopisać szczegóły referencji lub domeny do notatek i dodać tag `blik_done`. Przy niektórych ogólnych wpisach BLIK trzeba najpierw potwierdzić parę. Można też naprawić zdublowany opis starszego wpisu z tagiem `blik_done`, jeśli odbiorca w notatkach zgadza się z wyciągiem. |
| Dodaj MCC | Jeśli potwierdzona para ma na wyciągu kod kategorii sprzedawcy, można dodać tag `mcc-XXXX`. Ten sam kod już obecny w Firefly nie wymaga korekty. Inny kod MCC wymaga ręcznego rozstrzygnięcia. |
| Przypisz kontrahenta | Aplikacja może zastąpić konto typu „unknown” aktywnym kontem kosztów dla wydatku lub kontem przychodów dla wpływu. Istniejące przypisanie do znanego kontrahenta pozostaje do ręcznej weryfikacji. |
| Utwórz konto kosztów | Gdy wydatek ma wystarczające dane o kontrahencie i brak odpowiedniego konta, aplikacja może zaproponować nazwę. Sam numer rachunku nie wystarcza do nazwania konta. Ucięta nazwa może wymagać potwierdzenia. |

Jeśli w danej grupie jest jeden surowy wpis BLIK po każdej stronie, czytelna domena z oznaczonego pola PDF pozwala pokazać potwierdzenie pary, nawet gdy format identyfikatora operatora jest nieznany. Zgodność daty, kwoty i waluty nadal jest wymagana. Przy kilku takich wpisach wybór par pozostaje ręczny.

Źródłem domeny z pola `WEB_PURCHASE` jest wyłącznie fragment między ostatnim `#` a znacznikiem. Aplikacja usuwa spacje w domenie, więc `##Nazwa sklepu#www.skl ep.pl WEB_PURCHASE` daje `sklep.pl`. W adresie z `http://` lub `https://` pomija protokół i szuka ukośnika za domeną, również jeśli PDF rozdzielił ukośniki w protokole spacją. Adres z protokołem i bez ukośnika za domeną może być ucięty, więc trafia do weryfikacji. Kilka domen w samym fragmencie lub dodatkowy tekst po kompletnej domenie również wymagają sprawdzenia.

Przy naprawie zdublowanego opisu nazwa odbiorcy z notatek może zostać potwierdzona przez etykietę z pola `##nazwa sklepu#domena WEB_PURCHASE`. Etykieta musi odpowiadać całej nazwie odbiorcy. Może też kończyć się dwuliterowym kodem zgodnym z końcówką domeny, jak `PL` przy `.pl`.

Przy wyborze kontrahenta aplikacja bierze pod uwagę dostępne dane, zależnie od rodzaju operacji. Dla karty korzysta z nazwy sprzedawcy i może pokazać dopasowania częściowe. Dla zwykłego przelewu może wskazać konto z numerem rachunku z wyciągu, nawet jeśli inne konto pasuje po nazwie. Dla BLIK domena i dane odbiorcy mogą pomóc wykorzystać wcześniejsze, zgodne przypisania. W zależności od dowodów aplikacja może wskazać preferowane konto albo zostawić wybór użytkownikowi.

Domena z pola `#online#` w opisie PayU może uzupełnić opis BLIK po potwierdzeniu pary. Pole może wskazywać wspólną platformę płatności, więc przypisanie właściwego kontrahenta wymaga osobnej weryfikacji w Firefly.

Nazwa nowego konta może zachować wielkość liter z wyciągu. Jednak kontrola konfliktu traktuje `Example Shop` i `EXAMPLE SHOP` jako tę samą nazwę. Jeśli potencjalne nowe konta pod taką nazwą mają na wyciągu różne numery rachunków, obie propozycje utworzenia trafiają do ręcznej weryfikacji.

## Co dzieje się po kliknięciu „Apply selected corrections”

1. Zapis obejmuje zaznaczone korekty na bieżącej stronie, maksymalnie 50 transakcji. BLIK, MCC i przypisanie kontrahenta dla tej samej transakcji mogą trafić do jednego zapisu.
2. Serwer zakłada blokadę zapisu dla korekt Alior i napraw przelewów własnych. Odczytuje aktualne dane z Firefly i przelicza porównanie. Jeśli choć jedna z wybranych propozycji zmieniła się od wyświetlenia lub brakuje wymaganego potwierdzenia, odrzuca partię przed zapisem.
3. Serwer przetwarza transakcje po kolei. Odczytuje bieżącą transakcję, sprawdza, czy nadal odpowiada propozycji, w razie potrzeby wyszukuje lub tworzy konto kosztów i wysyła aktualizację z wyłączonymi regułami i webhookami Firefly.
4. Po zapisie ponownie odczytuje transakcję. Sprawdza wybrane zmiany oraz pozostałe pola objęte kontrolą. Gdy wyniku zapisu nie da się potwierdzić, nie zaczyna kolejnych pozycji. Nie cofa korekt już zapisanych.
5. Widok odświeża porównanie i salda. Jeśli przeglądarka może wygenerować identyfikator postępu, widok pokazuje postęp w trakcie zapisu. Bez niego wynik pojawia się po zakończeniu.

| Status | Co zrobić |
| --- | --- |
| `applied` | Odczyt z Firefly potwierdził zmianę. |
| `rejected` | Pozycja została odrzucona, np. Firefly zwrócił błąd walidacji `400` lub `422`. Pozostałe pozycje mogą przejść. |
| `pending_verification` | Zapis mógł się udać. Sprawdź odświeżone porównanie i wpis w Firefly przed ponowieniem. |
| `not_processed` | Nie wykonano zapisu dla tej pozycji, np. po przerwaniu partii lub upływie czasu. Można ją wybrać ponownie po odświeżeniu. |

Blokada dotyczy operacji w Toolkicie. Edycja bezpośrednio w Firefly nadal może zbiec się w czasie z zapisem.

## Przelew własny ma osobny przebieg

Gdy PDF pozwala wskazać oba własne rachunki typu `asset`, aplikacja może zaproponować przekształcenie istniejącego wpisu w przelew. Sprawdza m.in. kwotę, kierunek, datę księgowania, walutę i stan rozliczenia. Niejednoznaczny przypadek trafia do ręcznej weryfikacji.

Jeśli są dwa wpisy i użytkownik potwierdzi właściwy przelew, może osobno oznaczyć drugi wpis tagiem `do-usuniecia`. Aplikacja nigdy go w tym kroku nie usuwa. Saldo może nadal uwzględniać oznaczony wpis, więc widok pokazuje też, jaki byłby wpływ jego pominięcia, jeśli da się to policzyć.

Kod: [reguły propozycji](../backend/src/services/reconciliation/alior_proposals.py), [zapis korekt](../backend/src/services/reconciliation/alior_corrections.py), [przelewy własne](../backend/src/services/reconciliation/alior_transfers.py).
