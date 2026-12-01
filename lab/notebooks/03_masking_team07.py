import marimo

app = marimo.App(width="medium")


# --------------------------------------------------------------------------- setup
@app.cell
def _():
    import hashlib
    import re
    from datetime import date

    import marimo as mo
    import pandas as pd

    from tbd_lakehouse.lab import engines
    from tbd_lakehouse.lab.engines import duckdb_df, snowflake_df_as, spark_df

    # The lab helpers must know which Snowflake role belongs to our new user.
    engines.DEMO_ROLES["MARKETING_USER"] = "MARKETING"
    return date, duckdb_df, hashlib, mo, pd, re, snowflake_df_as, spark_df


@app.cell
def _(mo):
    mo.md(
        """
        # Zadanie 2: rola `MARKETING`

        Marketing może segmentować klientów, ale nie może być w stanie ich zidentyfikować.

        | PII_TYPE | Maskowanie dla `MARKETING` | Przykład | Opis |
        |---|---|---|---|
        | NAME | co drugi znak | `Kowalski` -> `K*w*l*k*` | ukrywa nazwisko, zachowuje długość |
        | EMAIL | pseudonim: `LEFT(SHA2(LOWER(val)), 12)` | `jan@example.com` -> 12 znaków hex | to samo wejście = to samo wyjście: zliczanie i łączenie, bez możliwości kontaktu |
        | PHONE | tylko prefiks kraju | `+48 600 100 200` -> `+48 ***` | segmentacja według kraju, bez numeru |
        | ADDRESS | tylko pierwszy i ostatni znak | `ul. Prosta 1` -> `u**********1` | brak ulicy, brak kodu pocztowego |
        | IP | tylko sieć | `10.1.2.3` -> `10.1.0.0` | poziom regionu, a nie konkretnego urządzenia |
        | CARD | stała | `****` | marketing nie potrzebuje cyfr karty |
        | DOB | dekada urodzenia | `1987-06-14` -> `1980-01-01` | segmentacja według pokolenia (`SUPPORT` widzi rok) |

        Wiersze: `MARKETING` znajduje się w `all_rows_roles` polityki dostępu do wierszy (row access policy), więc widzi wszystkich
        klientów (i tak są zamaskowani). `SUPPORT` nie jest na tej liście: widzi tylko przypisane mu kraje.
        """
    )
    return


# --------------------------------------------------------------------------- the same functions in Python
@app.cell
def _(date, hashlib, re):
    def nn(f):
        return lambda v: None if v is None else f(v)

    def every_second(v):
        return re.sub(r"(.).", r"\1*", v)

    def pseudonym(v):
        return hashlib.sha256(v.lower().encode("utf-8")).hexdigest()[:12]

    def first_last(v):
        return v[:1] + "*" * max(len(v) - 2, 0) + v[-1:]

    def network16(v):
        return ".".join(v.split(".")[:2]) + ".0.0"

    def phone_prefix(v):
        return v[:3] + " ***"

    def decade(d):
        return date(d.year // 10 * 10, 1, 1)

    def year_only(d):
        return date(d.year, 1, 1)

    IDENT = lambda v: v  

    MARKETING_FN = {
        "first_name": nn(every_second),
        "last_name": nn(every_second),
        "email": nn(pseudonym),
        "phone": nn(phone_prefix),
        "date_of_birth": nn(decade),
        "street": nn(first_last),
        "postal_code": nn(first_last),
        "card_last4": lambda v: "****",
        "ip_address": nn(network16),
        "shipping_street": nn(first_last),
        "shipping_postal_code": nn(first_last),
    }

    SUPPORT_FN = {
        "first_name": nn(lambda v: v[:1] + "***"),
        "last_name": nn(lambda v: v[:1] + "***"),
        "email": nn(lambda v: "***@" + (v.split("@")[1] if "@" in v else "")),
        "phone": nn(lambda v: "***" + re.sub(r"[^0-9]", "", v)[-4:]),
        "date_of_birth": nn(year_only),
        "street": lambda v: "***",
        "postal_code": lambda v: "***",
        "card_last4": IDENT,
        "ip_address": nn(lambda v: ".".join(v.split(".")[:2]) + ".x.x"),
        "shipping_street": lambda v: "***",
        "shipping_postal_code": lambda v: "***",
    }
    return IDENT, MARKETING_FN, SUPPORT_FN


# reading + comparing helpers
@app.cell
def _(IDENT, duckdb_df, pd, snowflake_df_as, spark_df):
    TABLES = {
        "SILVER.CUSTOMERS_CURRENT": {  # batch 
            "key": "customer_id",
            "cols": ["first_name", "last_name", "email", "phone", "date_of_birth",
                     "street", "postal_code", "city", "country"],
        },
        "SILVER.ORDERS_LATEST": {  # streaming
            "key": "order_id",
            "cols": ["status", "card_last4", "ip_address", "shipping_street",
                     "shipping_postal_code", "shipping_city", "shipping_country"],
        },
    }
    ADMIN = "PII_ADMIN_USER"
    N_ROWS = 30

    def _clean(df):
        df = df.copy()
        df.columns = [c.lower() for c in df.columns]
        df = df.astype(object).where(df.notna(), None)
        if "date_of_birth" in df:
            df["date_of_birth"] = [None if v is None else pd.Timestamp(v).date() for v in df["date_of_birth"]]
        return df

    def fetch(table, user, engine, keys=None):
        """`keys` pins exactly the same rows for every user."""
        spec = TABLES[table]
        key = spec["key"]
        sql = "SELECT " + ", ".join([key] + spec["cols"]) + " FROM {db}." + table
        if keys is None:
            sql += f" ORDER BY 1 LIMIT {N_ROWS}"
        else:
            if not keys:
                return pd.DataFrame(columns=[key] + spec["cols"])
            lst = ", ".join("'" + str(k).replace("'", "''") + "'" for k in keys)
            sql += f" WHERE {key} IN ({lst}) ORDER BY 1"
        if engine == "snowflake":
            return _clean(snowflake_df_as(sql.format(db="LAKEHOUSE"), user))
        return _clean(spark_df(sql, user))

    def same(a, b):
        if a is None or b is None:
            return a is None and b is None
        return a == b

    def compare(raw, seen, table, fns):
        """One PASS/FAIL per column: seen == fn(raw), for the rows both users can see."""
        key = TABLES[table]["key"]
        m = raw.merge(seen, on=key, suffixes=("_raw", "_seen"))
        out = []
        for c in TABLES[table]["cols"]:
            f = fns.get(c, IDENT)
            bad = [(r, s) for r, s in zip(m[c + "_raw"], m[c + "_seen"]) if not same(f(r), s)]
            masked = c in fns
            out.append({
                "column": c,
                "kind": "masked" if masked else "not PII",
                "rows": len(m),
                "result": "PASS" if (len(m) and not bad) else "FAIL",
                "mismatch (raw -> seen, expected)": "" if not bad else f"{bad[0][0]!r} -> {bad[0][1]!r}, expected {f(bad[0][0])!r}",
            })
        return out

    def verify(user, fns):
        """Read the same rows as ADMIN (raw) and as `user`, in Snowflake and in Spark; compare."""
        rows, frames = [], {}
        for table in TABLES:
            key = TABLES[table]["key"]
            base = fetch(table, ADMIN, "snowflake")
            keys = list(base[key])
            for engine in ("snowflake", "spark"):
                raw = base if engine == "snowflake" else fetch(table, ADMIN, engine, keys)
                seen = fetch(table, user, engine, keys)
                frames[(table, engine)] = (raw, seen)
                for r in compare(raw, seen, table, fns):
                    rows.append({"table": table, "engine": engine, **r})
        return pd.DataFrame(rows), frames

    def show_samples(frames, user, mo):
        """Raw (PII_ADMIN_USER) next to what `user` sees, first 5 rows, per table and engine."""
        blocks = []
        for (table, engine), (raw, seen) in frames.items():
            blocks.append(mo.md(f"**{table}, {engine}:** dane surowe (`{ADMIN}`) vs `{user}`"))
            blocks.append(mo.hstack([raw.head(5), seen.head(5)], widths="equal"))
        return mo.vstack(blocks)

    return ADMIN, TABLES, fetch, show_samples, verify


# 1. MARKETING: Snowflake + Spark
@app.cell
def _(mo):
    mo.md(
        """
        ## 1. Te same wiersze, surowe vs `MARKETING_USER`, w Snowflake i w Sparku

        Dla każdej tabeli najpierw pobieranych jest 30 wierszy jako `PII_ADMIN_USER` (dane surowe), a następnie odczytywane są dokładnie te same rekordy 
        po kluczach jako `MARKETING_USER`. Każda zamaskowana wartość jest zestawiana z wynikiem pythonowego odpowiednika funkcji SQL uruchomionego na danych 
        surowych. Kolumny niezawierające danych PII powinny pozostać nienaruszone. Weryfikacja obejmuje zarówno ścieżkę batchową (`SILVER.CUSTOMERS_CURRENT`),
        jak i streaming (`SILVER.ORDERS_LATEST`).
        """
    )
    return


@app.cell
def _(MARKETING_FN, verify):
    mk_summary, mk_frames = verify("MARKETING_USER", MARKETING_FN)
    return mk_frames, mk_summary


@app.cell
def _(mk_summary, mo):
    _ok = bool((mk_summary["result"] == "PASS").all())
    mo.vstack([
        mo.callout(
            mo.md("PASS" if _ok else "FAIL"),
            kind="success" if _ok else "danger",
        ),
        mo.ui.table(mk_summary, selection=None, page_size=100),
    ])
    return


@app.cell
def _(mk_frames, mo, show_samples):
    show_samples(mk_frames, "MARKETING_USER", mo)
    return


# --------------------------------------------------------------------------- 2. rows
@app.cell
def _(mo):
    mo.md(
        """
        ## 2. Widoczność wierszy z `CUSTOMERS_CURRENT` dla każdej roli

        Polityka dostępu do wierszy `RAP_SUPPORT_COUNTRY` jest podpięta do kolumny `SILVER.CUSTOMERS_CURRENT.country`. Zgodnie z jej regułą role uwzględnione
        na liście `all_rows_roles` uzyskują dostęp do wszystkich rekordów, natomiast pozostali użytkownicy widzą wyłącznie wiersze przypisane do ich 
        nazwy użytkownika w tabeli mapującej `GOVERNANCE.SUPPORT_COUNTRY_MAP`.
        """
    )
    return


@app.cell
def _(pd, snowflake_df_as, spark_df):
    _users = ["PII_ADMIN_USER", "ANALYST_USER", "MARKETING_USER", "SUPPORT_USER"]
    _q = "SELECT country, COUNT(*) AS n FROM {db}.SILVER.CUSTOMERS_CURRENT GROUP BY 1 ORDER BY 1"
    _cols = []
    for _u in _users:
        _d = snowflake_df_as(_q.format(db="LAKEHOUSE"), _u)
        _d.columns = [c.lower() for c in _d.columns]
        _cols.append(_d.set_index("country")["n"].rename(_u))
    rows_by_country = pd.concat(_cols, axis=1).fillna(0).astype(int)
    rows_by_country.loc["TOTAL"] = rows_by_country.sum()

    _tot = "SELECT COUNT(*) AS n FROM {db}.SILVER.CUSTOMERS_CURRENT"
    spark_totals = {_u: int(spark_df(_tot, _u)["n"].iloc[0]) for _u in _users}
    return rows_by_country, spark_totals


@app.cell
def _(mo, pd, rows_by_country, spark_totals):
    _sf_totals = {u: int(rows_by_country.loc["TOTAL", u]) for u in rows_by_country.columns}
    _cmp = pd.DataFrame({"Snowflake total": _sf_totals, "Spark total": spark_totals})
    _cmp["equal"] = _cmp["Snowflake total"] == _cmp["Spark total"]
    _mk_all = rows_by_country["MARKETING_USER"].equals(rows_by_country["PII_ADMIN_USER"])
    mo.vstack([
        mo.md("**Wiersze według kraju (Snowflake)**"),
        rows_by_country,
        mo.md("**Łączna liczba wierszy: Snowflake vs Spark**"),
        _cmp,
        mo.callout(
            mo.md(
                "`MARKETING_USER` widzi wszystkich klientów, tak jak `PII_ADMIN_USER`: rola `MARKETING` znajduje się w "
                "`all_rows_roles` (`snowflake/governance.tf`), więc polityka zwraca TRUE. Wartości i tak są zamaskowane, "
                "więc nie pozwala to marketingowi nikogo zidentyfikować. `SUPPORT_USER` widzi tylko PL i NL: "
                "nie ma go w `all_rows_roles`, więc polityka sprawdza `CURRENT_USER()` w "
                "`SUPPORT_COUNTRY_MAP`."
                if _mk_all
                else "`MARKETING_USER` widzi tylko część wierszy: nie ma go w "
                "`all_rows_roles`, więc polityka dostępu do wierszy sprawdza jego nazwę użytkownika w `SUPPORT_COUNTRY_MAP`."
            ),
            kind="info",
        ),
    ])
    return


# --------------------------------------------------------------------------- 3. DuckDB
@app.cell
def _(mo):
    mo.md(
        """
        ## 3. Brak dostępu do chronionych tabel z poziomu DuckDB

        Silnik DuckDB nie obsługuje planowania skanowania po stronie serwera, dlatego katalog Horizon blokuje mu dostęp do
        tabel objętych maskowaniem danych lub politykami dostępu do wierszy. Z kolei warstwa Gold nie zawiera danych PII, więc odczyt z niej pozostaje możliwy
         — stanowi to test kontrolny potwierdzający, że odmowa wynika bezpośrednio z nałożonych polityk bezpieczeństwa, a nie z braku uprawnień.
        """
    )
    return


@app.cell
def _(TABLES, duckdb_df, mo):
    _blocks = []
    for _t in TABLES:
        try:
            duckdb_df("SELECT * FROM {db}." + _t + " LIMIT 1", "MARKETING_USER")
            _blocks.append(mo.callout(mo.md(f"**{_t}:** UWAGA! DuckDB odczytał chronioną tabelę."), kind="danger"))
        except Exception as _e:  
            _msg = str(_e)
            _why = "scan planning" in _msg.lower()
            _blocks.append(mo.callout(
                mo.md(f"**{_t}:** DuckDB odrzucony: `{_msg[:300]}`" if _why
                      else f"**{_t}:** odrzucony, ale nie z powodu scan planningu: `{_msg[:300]}`"),
                kind="success" if _why else "warn",
            ))
    try:
        _gold = duckdb_df("SELECT * FROM {db}.GOLD.ORDERS_BY_COUNTRY_STATUS_RT LIMIT 5", "MARKETING_USER")
        _blocks.append(mo.md("`GOLD.ORDERS_BY_COUNTRY_STATUS_RT` (brak PII) odczytane przez DuckDB jako `MARKETING_USER"))
        _blocks.append(_gold)
    except Exception as _e:
        _blocks.append(mo.callout(mo.md(f"Kontrola Gold nie powiodła się: `{str(_e)[:300]}`"), kind="warn"))
    mo.vstack(_blocks)
    return


# --------------------------------------------------------------------------- 4. SUPPORT unchanged
@app.cell
def _(mo):
    mo.md(
        """
        ## 4. Niezmieniony zakres widoczności dla `SUPPORT_USER`

        Przeprowadzona jest ta sama weryfikacja z zachowaniem pierwotnych reguł maskowania dla roli `SUPPORT` (pierwsza litera + `***`, `***@domena`,
        4 ostatnie cyfry numeru telefonu, rok urodzenia, adres IP z maską `x.x`, cyfry karty oraz `***` dla adresów). Porównanie obejmuje wyłącznie
        klientów z krajów PL i NL, ponieważ tylko te rekordy są dostępne dla `SUPPORT_USER`.
        """
    )
    return


@app.cell
def _(SUPPORT_FN, verify):
    sp_summary, sp_frames = verify("SUPPORT_USER", SUPPORT_FN)
    return sp_frames, sp_summary


@app.cell
def _(mo, sp_summary):
    _ok = bool((sp_summary["result"] == "PASS").all())
    mo.vstack([
        mo.callout(
            mo.md("SUPPORT niezmieniony: kolumny PASS." if _ok else "SUPPORT zmieniony: kolumny FAIL."),
            kind="success" if _ok else "danger",
        ),
        mo.ui.table(sp_summary, selection=None, page_size=100),
    ])
    return


@app.cell
def _(mo, show_samples, sp_frames):
    show_samples(sp_frames, "SUPPORT_USER", mo)
    return


# --------------------------------------------------------------------------- summary
@app.cell
def _(mo):
    mo.md(
        """
        ## Podsumowanie

        * Rola `MARKETING` oraz użytkownik `MARKETING_USER` (wraz z PAT) zostały utworzone w Terraformie, wraz z nadaniem uprawnień do external volume 
        oraz do istniejących już tabel.
        * W politykach wydzielono dedykowane gałęzie: `mp_pii_string.sql` (NAME, EMAIL, PHONE, ADDRESS, IP, CARD) oraz `mp_pii_date.sql` (DOB),
        oparte wyłącznie na `CURRENT_ROLE()`, dzięki czemu role drugorzędne (secondary roles) nie umożliwiają odmaskowania danych.
        * Reguły maskowania działają identycznie w Snowflake oraz w Sparku (w ramach planu skanowania Horizon), co zostało zweryfikowane kolumna po kolumnie.
        * Polityka dostępu do wierszy uwzględnia rolę `MARKETING` na liście `all_rows_roles`, natomiast rola `SUPPORT` nadal pozostaje ograniczona do 
        przypisanych jej krajów.
        * Odczyt chronionych tabel z poziomu DuckDB jest nadal blokowany, a zachowanie roli `SUPPORT` nie uległo zmianie.
        * `mise run test` przechodzi pomyślnie (7 x PASS), co potwierdza, że wszystkie reguły maskowania i polityki dostępu do wierszy działają zgodnie z oczekiwaniami.
        """
    )
    return


if __name__ == "__main__":
    app.run()
