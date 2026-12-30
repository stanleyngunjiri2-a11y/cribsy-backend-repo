from datetime import date
from decimal import Decimal

from app.extensions import db
from app.models import Expense, RentInvoice, RentPayment
from tests.helpers import auth_header, make_property, make_tenancy, make_user


def setup_landlord(app):
    landlord = make_user("landlord")
    tenant = make_user("tenant")
    prop = make_property(landlord, name="Finance House")
    tenancy = make_tenancy(tenant, prop)
    return landlord, tenant, prop, tenancy


def create_schedule(client, landlord, prop, **overrides):
    body = {
        "property_id": prop.id,
        "amount": 30000,
        "frequency": "monthly",
        "start_date": "2026-01-15",
        "due_day": 20,
    }
    body.update(overrides)
    return client.post(
        "/api/landlord/rent-schedules",
        json=body,
        headers=auth_header(landlord),
    )


def test_monthly_invoice_generation_is_retry_safe_and_uses_due_day(client, app):
    landlord, _, prop, _ = setup_landlord(app)
    response = create_schedule(client, landlord, prop)
    assert response.status_code == 201
    schedule_id = response.get_json()["id"]

    url = f"/api/landlord/rent-schedules/{schedule_id}/generate-invoices"
    first = client.post(url, json={"through_date": "2026-02-20"}, headers=auth_header(landlord))
    retry = client.post(url, json={"through_date": "2026-02-20"}, headers=auth_header(landlord))

    assert first.status_code == 200
    assert first.get_json()["created"] == 2
    assert retry.status_code == 200
    assert retry.get_json()["created"] == 0
    assert RentInvoice.query.count() == 2
    rows = first.get_json()["invoices"]
    assert [(row["period_start"], row["period_end"], row["due_date"]) for row in rows] == [
        ("2026-01-15", "2026-02-14", "2026-01-20"),
        ("2026-02-15", "2026-03-14", "2026-02-20"),
    ]


def test_weekly_invoice_periods_use_schedule_start_as_anchor(client, app):
    landlord, _, prop, _ = setup_landlord(app)
    schedule = create_schedule(
        client,
        landlord,
        prop,
        amount="1250.50",
        frequency="weekly",
        start_date="2026-01-01",
    ).get_json()

    response = client.post(
        f"/api/landlord/rent-schedules/{schedule['id']}/generate-invoices",
        json={"through_date": "2026-01-15"},
        headers=auth_header(landlord),
    )

    assert response.status_code == 200
    invoices = response.get_json()["invoices"]
    assert len(invoices) == 3
    assert [(row["period_start"], row["period_end"], row["due_date"]) for row in invoices] == [
        ("2026-01-01", "2026-01-07", "2026-01-01"),
        ("2026-01-08", "2026-01-14", "2026-01-08"),
        ("2026-01-15", "2026-01-21", "2026-01-15"),
    ]
    assert invoices[0]["amount"] == 1250.5


def test_payments_are_allocated_oldest_due_first(client, app):
    landlord, _, prop, tenancy = setup_landlord(app)
    schedule = create_schedule(
        client,
        landlord,
        prop,
        start_date="2026-01-01",
        due_day=1,
    ).get_json()
    client.post(
        f"/api/landlord/rent-schedules/{schedule['id']}/generate-invoices",
        json={"through_date": "2026-02-01"},
        headers=auth_header(landlord),
    )
    db.session.add(RentPayment(
        tenancy_id=tenancy.id,
        amount=35000,
        paid_on=date.today(),
        reference="TWO-PERIODS",
        status="paid",
    ))
    db.session.commit()

    rows = client.get(
        "/api/landlord/invoices",
        headers=auth_header(landlord),
    ).get_json()
    rows.sort(key=lambda row: row["period_start"])

    assert [(row["paid_amount"], row["balance"], row["status"]) for row in rows] == [
        (30000, 0, "paid"),
        (5000, 25000, "partially_paid"),
    ]


def test_schedule_edits_leave_issued_invoice_unchanged(client, app):
    landlord, _, prop, _ = setup_landlord(app)
    schedule = create_schedule(
        client,
        landlord,
        prop,
        start_date="2026-01-01",
        due_day=1,
    ).get_json()
    url = f"/api/landlord/rent-schedules/{schedule['id']}"
    client.post(
        f"{url}/generate-invoices",
        json={"through_date": "2026-01-01"},
        headers=auth_header(landlord),
    )
    existing = RentInvoice.query.one()

    update = client.patch(url, json={"amount": 35000}, headers=auth_header(landlord))
    assert update.status_code == 200
    db.session.refresh(existing)
    assert existing.amount == Decimal("30000.00")

    start_change = client.patch(
        url,
        json={"start_date": "2026-01-02"},
        headers=auth_header(landlord),
    )
    assert start_change.status_code == 409

    generated = client.post(
        f"{url}/generate-invoices",
        json={"through_date": "2026-02-01"},
        headers=auth_header(landlord),
    )
    assert generated.status_code == 200
    assert [row["amount"] for row in generated.get_json()["invoices"]] == [30000, 35000]


def test_payment_updates_recalculate_partial_and_overdue_balances(client, app):
    landlord, _, prop, tenancy = setup_landlord(app)
    today = date.today()
    schedule = create_schedule(
        client,
        landlord,
        prop,
        start_date=today.replace(day=1).isoformat(),
        due_day=1,
    ).get_json()
    client.post(
        f"/api/landlord/rent-schedules/{schedule['id']}/generate-invoices",
        json={"through_date": today.isoformat()},
        headers=auth_header(landlord),
    )
    invoice = RentInvoice.query.one()

    payment = RentPayment(
        tenancy_id=tenancy.id,
        amount=10000,
        paid_on=today,
        reference="PARTIAL-1",
        status="paid",
    )
    db.session.add(payment)
    db.session.commit()

    response = client.get("/api/landlord/invoices", headers=auth_header(landlord))
    row = response.get_json()[0]
    assert row["id"] == invoice.id
    assert row["paid_amount"] == 10000
    assert row["balance"] == 20000
    assert row["status"] == "partially_paid"
    assert row["is_overdue"] is True

    payment.amount = 30000
    db.session.commit()
    paid = client.get(f"/api/landlord/invoices/{invoice.id}", headers=auth_header(landlord))
    assert paid.get_json()["status"] == "paid"
    assert paid.get_json()["balance"] == 0

    payment.status = "pending"
    db.session.commit()
    unpaid = client.get(f"/api/landlord/invoices/{invoice.id}", headers=auth_header(landlord))
    assert unpaid.get_json()["status"] == "overdue"
    assert unpaid.get_json()["balance"] == 30000


def test_expenses_and_report_include_both_range_boundaries(client, app):
    landlord, _, prop, tenancy = setup_landlord(app)
    today = date.today()
    schedule = create_schedule(
        client,
        landlord,
        prop,
        start_date=today.isoformat(),
        due_day=28,
    ).get_json()
    client.post(
        f"/api/landlord/rent-schedules/{schedule['id']}/generate-invoices",
        json={"through_date": today.isoformat()},
        headers=auth_header(landlord),
    )
    db.session.add(RentPayment(
        tenancy_id=tenancy.id,
        amount=30000,
        paid_on=today,
        reference="REPORT-PAID",
        status="paid",
    ))
    db.session.commit()

    expense = client.post(
        "/api/landlord/expenses",
        json={
            "property_id": prop.id,
            "category": "Repairs",
            "amount": "2500.50",
            "expense_date": today.isoformat(),
            "description": "Replaced a tap.",
        },
        headers=auth_header(landlord),
    )
    assert expense.status_code == 201
    assert expense.get_json()["amount"] == 2500.5

    report = client.get(
        f"/api/landlord/financial-report?from={today.isoformat()}&to={today.isoformat()}",
        headers=auth_header(landlord),
    )
    assert report.status_code == 200
    assert report.get_json() == {
        "from": today.isoformat(),
        "to": today.isoformat(),
        "total_invoiced": 30000,
        "total_collected": 30000,
        "outstanding_balance": 0,
        "overdue_balance": 0,
        "total_expenses": 2500.5,
        "net_income": 27499.5,
    }
    assert Expense.query.one().amount == Decimal("2500.50")


def test_landlords_cannot_read_or_modify_another_landlords_financial_records(client, app):
    landlord, _, prop, _ = setup_landlord(app)
    schedule = create_schedule(client, landlord, prop).get_json()
    other_landlord = make_user("landlord")

    assert client.get(
        "/api/landlord/rent-schedules",
        headers=auth_header(other_landlord),
    ).get_json() == []
    assert client.patch(
        f"/api/landlord/rent-schedules/{schedule['id']}",
        json={"amount": 100},
        headers=auth_header(other_landlord),
    ).status_code == 404

    expense = client.post(
        "/api/landlord/expenses",
        json={
            "category": "Utilities",
            "amount": 500,
            "expense_date": date.today().isoformat(),
        },
        headers=auth_header(landlord),
    ).get_json()
    assert client.get(
        "/api/landlord/expenses",
        headers=auth_header(other_landlord),
    ).get_json() == []
    assert client.delete(
        f"/api/landlord/expenses/{expense['id']}",
        headers=auth_header(other_landlord),
    ).status_code == 404


def test_schedule_and_expense_inputs_validate_dates_and_amounts(client, app):
    landlord, _, prop, _ = setup_landlord(app)
    response = create_schedule(
        client,
        landlord,
        prop,
        amount="1.001",
        due_day=29,
    )
    assert response.status_code == 400
    assert {"amount", "due_day"} <= set(response.get_json()["fields"])

    response = client.post(
        "/api/landlord/expenses",
        json={"category": "Other", "amount": -2, "expense_date": "not-a-date"},
        headers=auth_header(landlord),
    )
    assert response.status_code == 400
    assert {"amount", "expense_date"} <= set(response.get_json()["fields"])
