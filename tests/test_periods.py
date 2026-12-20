import datetime as dt

import pytest

from my_bank_api.periods import Periods

API = "/api/v1"
D = dt.date


def _set(client, month, start, **kw):
    return client.put(f"{API}/periods/starts/{month}", json={"start": start, **kw})


def _rule(client, **kw):
    return client.patch(f"{API}/periods/settings", json=kw)


def test_calendar_months_by_default():
    p = Periods()
    for day in (D(2026, 1, 1), D(2026, 2, 28), D(2028, 2, 29), D(2026, 12, 31)):
        assert p.month_of(day) == day.replace(day=1)
    assert (p.start(D(2026, 2, 1)), p.end(D(2026, 2, 1))) == (D(2026, 2, 1), D(2026, 2, 28))


@pytest.mark.parametrize("start_day", range(1, 32))
@pytest.mark.parametrize("previous", [True, False])
def test_every_day_belongs_to_exactly_one_period(start_day, previous):
    p = Periods(start_day, previous)
    day = D(2027, 1, 1)
    while day < D(2029, 1, 1):
        month = p.month_of(day)
        assert p.start(month) <= day <= p.end(month)
        day += dt.timedelta(days=1)


def test_issue_4_example():
    """Paie le 25/11, le 18/12, puis le 25/01 : du 18/12 au 24/01 = un seul mois, janvier."""
    p = Periods(25, True, {D(2027, 1, 1): D(2026, 12, 18)})
    assert (p.start(D(2026, 12, 1)), p.end(D(2026, 12, 1))) == (D(2026, 11, 25), D(2026, 12, 17))
    assert (p.start(D(2027, 1, 1)), p.end(D(2027, 1, 1))) == (D(2026, 12, 18), D(2027, 1, 24))
    assert p.month_of(D(2026, 12, 17)) == D(2026, 12, 1)
    assert p.month_of(D(2026, 12, 18)) == p.month_of(D(2027, 1, 24)) == D(2027, 1, 1)
    assert p.month_of(D(2027, 1, 25)) == D(2027, 2, 1)


def test_settings_and_starts(client, monkeypatch):
    monkeypatch.setattr("my_bank_api.routers.periods.today", lambda: D(2026, 12, 20))
    [out] = client.get(f"{API}/periods").json()
    assert (out["start_day"], out["starts"]) == (1, [])
    assert out["current"] == {"month": "2026-12", "start": "2026-12-01", "end": "2026-12-31", "custom": False}
    assert _rule(client, start_day=25).json()["current"]["start"] == "2026-11-25"
    out = _set(client, "2027-01", "2026-12-18").json()
    assert out["current"] == {"month": "2027-01", "start": "2026-12-18", "end": "2027-01-24", "custom": True}
    assert (out["previous"]["end"], out["next"]["start"]) == ("2026-12-17", "2027-01-25")
    assert out["starts"] == [{"month": "2027-01", "start": "2026-12-18"}]
    out = _set(client, "2027-01", None).json()
    assert out["starts"] == [] and out["current"]["month"] == "2026-12"
    assert _set(client, "2027-01", None).status_code == 404
    assert _rule(client, previous_month=False).json()["current"] == {
        "month": "2026-11", "start": "2026-11-25", "end": "2026-12-24", "custom": False,
    }


def test_refused_starts_change_nothing(client):
    assert _rule(client, start_day=0).status_code == _rule(client, start_day=32).status_code == 422
    assert _set(client, "2027-01", "2026-11-30").status_code == 422  # plus d'un mois avant
    assert _set(client, "2027-01", "2027-02-01").status_code == 422
    assert _set(client, "2027-01", "2026-12-01").status_code == 422  # décembre commence aussi le 1er/12
    assert _set(client, "2027-01", "2026-12-18").status_code == 200
    # règle qui ferait commencer décembre le 20/12, après janvier (18/12)
    assert _rule(client, start_day=20, previous_month=False).status_code == 422
    [out] = client.get(f"{API}/periods").json()
    assert (out["start_day"], out["previous_month"], len(out["starts"])) == (1, True, 1)
    assert client.get(f"{API}/periods", params={"profile_id": 99}).status_code == 404


def test_report_follows_periods(client, make):
    acc = make.account()
    food = make.category("Alimentation")
    for date, amount in (("2026-11-24", "-1"), ("2026-11-25", "-2"), ("2026-12-17", "-4"), ("2026-12-18", "-8"), ("2027-01-24", "-16"), ("2027-01-25", "-32")):
        make.tx(acc["id"], amount, date, category_id=food["id"])
    b = client.post(f"{API}/budgets", json={"account_id": acc["id"], "name": "B", "start_month": "2026-12", "months": 2}).json()

    def actual():
        r = client.get(f"{API}/budgets/{b['id']}/report").json()
        assert r["months"] == ["2026-12", "2027-01"] == [p["month"] for p in r["periods"]]
        return r["rows"][0]["actual"]

    assert actual() == ["12.00", "48.00"]  # calendrier : 4 + 8, 16 + 32
    _rule(client, start_day=25)
    _set(client, "2027-01", "2026-12-18")
    assert actual() == ["6.00", "24.00"]


def test_periods_are_per_profile(client):
    other = client.post(f"{API}/profiles", json={"name": "Bruno"}).json()["id"]
    _rule(client, profile_id=other, start_day=10)
    _set(client, "2027-01", "2026-12-12", profile_id=other)
    first, second = client.get(f"{API}/periods").json()
    assert (first["start_day"], first["starts"]) == (1, [])
    assert second["profile_id"] == other and second["start_day"] == 10
    assert client.delete(f"{API}/profiles/{other}").status_code == 204
    assert len(client.get(f"{API}/periods").json()) == 1
