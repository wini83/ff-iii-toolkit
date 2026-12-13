# Wyciąg PDF Alior — dopasowanie transakcji

Funkcja **Transactions → Statement review** porównuje operacje i salda z wyciągu PDF Alior z danymi w Firefly III. Porównanie jest tylko do odczytu. Zmiany w Firefly wymagają osobnego zatwierdzenia w widoku [proponowanych korekt](alior-statement-corrections.md).

## Jak działa porównanie

1. **Ustal rachunek.** Aplikacja odczytuje z PDF numer rachunku, walutę, okres, salda oraz operacje. Szuka kont typu `asset` w Firefly o tym samym numerze rachunku lub IBAN-ie. Gdy pasuje kilka kont, wybór należy do użytkownika.
2. **Znajdź kandydatów.** Ruch na wybranym koncie w Firefly musi mieć tę samą kwotę ze znakiem i walutę co wiersz na wyciągu. Wydatek `−42,50 PLN` może pasować do wydatku `−42,50 PLN`, a wpływ `+42,50 PLN` jest innym ruchem.
3. **Sprawdź, co łączy wpisy.** Mocnym dowodem jest np. zgodny sprzedawca przy płatności kartą, zgodna referencja BLIK, zgodny numer rachunku kontrahenta lub zgodny tytuł przelewu. Sam ogólny opis BLIK, nazwa kontrahenta albo konto zastępcze dają słabszą podstawę. Sprzeczne dane, np. dwie różne referencje BLIK tego samego rodzaju, mogą wykluczyć parę.
4. **Sprawdź daty w kolejności.** Najpierw aplikacja szuka mocnych dopasowań z datą księgowania. Dla pozostałych pozycji sprawdza poprzedni i następny dzień oraz datę operacji z PDF, jeśli jest inna. Kandydat z innej daty wymaga mocnego dowodu i trafia do weryfikacji. Na końcu aplikacja pokazuje słabsze pary z tej samej daty księgowania.
5. **Rozstrzygnij pary i grupy.** Jeśli kilka wpisów wskazuje na te same transakcje, aplikacja sprawdza je razem. Jeśli każdy wpis ma jednego mocnego kandydata i kandydaci się nie powtarzają, wydziela wszystkie pary. W grupie o równych liczbach wpisów może też wydzielić mocną parę, gdy wpis z Alior ma tylko jednego zgodnego kandydata, a dla reszty nadal da się znaleźć osobne wpisy Firefly. Pozostałe operacje podlegają zwykłym regułom. Raz rozpatrzony wpis nie bierze udziału w kolejnych etapach.

## Jak czytać wynik

| Wynik | Co oznacza |
| --- | --- |
| `confirmed` | Jeden wpis z PDF i jedna transakcja w Firefly z mocnym dowodem zgodności. |
| `balanced_group` | Liczba wpisów się zgadza, ale grupa nie potwierdza konkretnych par. Tak jest też przy jednej parze z ogólnym opisem BLIK bez mocniejszego dowodu. |
| `count_mismatch` | W grupie podobnych operacji liczba wpisów różni się między PDF a Firefly. |
| `review` | Słaby dowód, niejednoznaczni kandydaci lub różnica dat księgowania. |
| `missing` / `extra` | Wpis pozostał odpowiednio tylko na wyciągu albo tylko w Firefly w okresie wyciągu. |
| `zero` | Operacja na wyciągu ma zerową kwotę i nie jest dopasowywana. |

Przykład: jeśli po obu stronach są po dwa wydatki kartą tego samego dnia, na tę samą kwotę i u tego samego sprzedawcy, aplikacja pokazuje zgodną liczebnie grupę. Mogą to być cztery wpisy opisujące dwie płatności, ale ich kolejność nie pozwala ustalić konkretnych par.

W takiej grupie wybierz **Match manually**, wskaż wpis Firefly obok każdej operacji Alior, którą rozpoznajesz, i użyj **Confirm selected pairs**. Możesz potwierdzić tylko część grupy. Każdy wpis Firefly można wykorzystać raz, a **Unpair entries** pozwala rozpiąć parę. Dopasowanie jest zapamiętane w otwartym podglądzie i samo niczego nie zapisuje do Firefly. Jeśli dane się zmienią, porównanie może poprosić o ponowne potwierdzenie.

Salda są porównywane osobno: saldo początkowe z PDF z saldem Firefly na dzień przed początkiem okresu, a saldo końcowe z saldem na ostatni dzień okresu. Zgodne salda nie rozstrzygają niejednoznacznych par. Przychodzące przelewy walutowe, dla których nie można ustalić kwoty na koncie docelowym, oraz pominięte transakcje wieloczęściowe i niepoprawne są raportowane osobno.

Kod: [porównanie operacji](../backend/src/services/reconciliation/alior_matching.py), [pobieranie danych i salda](../backend/src/services/reconciliation/alior_review.py).
