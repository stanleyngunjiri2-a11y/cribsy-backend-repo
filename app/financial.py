"""Rent invoice generation and payment allocation helpers."""
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from .models import RentInvoice, RentPayment

ZERO = Decimal("0.00")


def add_months(value, months, anchor_day):
    month_index = value.year * 12 + value.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    return date(year, month, min(anchor_day, monthrange(year, month)[1]))


def next_period_start(value, frequency, anchor_day):
    if frequency == "weekly":
        return value + timedelta(days=7)
    if frequency == "monthly":
        return add_months(value, 1, anchor_day)
    if frequency == "quarterly":
        return add_months(value, 3, anchor_day)
    return add_months(value, 12, anchor_day)


def invoice_due_date(period_start, frequency, due_day):
    if frequency != "monthly":
        return period_start

    due = date(period_start.year, period_start.month, due_day)
    if due < period_start:
        next_month = add_months(period_start.replace(day=1), 1, 1)
        due = date(next_month.year, next_month.month, due_day)
    return due


def generate_schedule_invoices(schedule, through_date, issue_date=None):
    """Create missing periods through a date; the database constraint is the final guard."""
    issue_date = issue_date or date.today()
    latest = (
        RentInvoice.query.filter_by(schedule_id=schedule.id)
        .order_by(RentInvoice.period_end.desc(), RentInvoice.id.desc())
        .first()
    )
    period_start = latest.period_end + timedelta(days=1) if latest else schedule.start_date
    anchor_day = schedule.start_date.day
    created = []

    while period_start <= through_date:
        if schedule.end_date and period_start > schedule.end_date:
            break
        following_start = next_period_start(period_start, schedule.frequency, anchor_day)
        period_end = following_start - timedelta(days=1)
        if schedule.end_date:
            period_end = min(period_end, schedule.end_date)

        invoice = RentInvoice.query.filter_by(
            schedule_id=schedule.id, period_start=period_start
        ).first()
        if invoice is None:
            invoice = RentInvoice(
                schedule_id=schedule.id,
                period_start=period_start,
                period_end=period_end,
                issue_date=issue_date,
                due_date=invoice_due_date(period_start, schedule.frequency, schedule.due_day),
                amount=schedule.amount,
            )
            created.append(invoice)
        period_start = following_start

    return created


def invoice_balances(invoices, as_of=None):
    """Apply confirmed payments oldest-due-first across each tenancy's invoices."""
    as_of = as_of or date.today()
    by_tenancy = defaultdict(list)
    for invoice in invoices:
        by_tenancy[invoice.schedule.tenancy_id].append(invoice)

    tenancy_ids = list(by_tenancy)
    payments = (
        RentPayment.query.filter(
            RentPayment.tenancy_id.in_(tenancy_ids),
            RentPayment.status == "paid",
            RentPayment.paid_on <= as_of,
        )
        .order_by(RentPayment.paid_on, RentPayment.id)
        .all()
        if tenancy_ids
        else []
    )
    paid_by_tenancy = defaultdict(lambda: ZERO)
    for payment in payments:
        paid_by_tenancy[payment.tenancy_id] += Decimal(payment.amount)

    results = {}
    for tenancy_id, tenancy_invoices in by_tenancy.items():
        remaining_paid = paid_by_tenancy[tenancy_id]
        for invoice in sorted(
            tenancy_invoices,
            key=lambda row: (row.due_date, row.period_start, row.id),
        ):
            amount = Decimal(invoice.amount)
            applied = min(amount, remaining_paid)
            remaining_paid -= applied
            balance = amount - applied
            is_overdue = balance > ZERO and invoice.due_date < as_of
            if balance == ZERO:
                status = "paid"
            elif applied > ZERO:
                status = "partially_paid"
            elif is_overdue:
                status = "overdue"
            else:
                status = "pending"
            results[invoice.id] = {
                "amount": amount,
                "paid_amount": applied,
                "balance": balance,
                "status": status,
                "is_overdue": is_overdue,
            }
    return results


def invoice_to_dict(invoice, financials):
    tenancy = invoice.schedule.tenancy
    amount = financials["amount"]
    balance = financials["balance"]
    return {
        "id": invoice.id,
        "schedule_id": invoice.schedule_id,
        "tenancy_id": tenancy.id,
        "tenant": tenancy.tenant_id,
        "tenant_name": tenancy.tenant.full_name,
        "property": tenancy.property_id,
        "property_name": tenancy.property.name,
        "unit_id": tenancy.unit_id,
        "period_start": invoice.period_start.isoformat(),
        "period_end": invoice.period_end.isoformat(),
        "issue_date": invoice.issue_date.isoformat(),
        "due_date": invoice.due_date.isoformat(),
        "amount": float(amount),
        "total_amount": float(amount),
        "paid_amount": float(financials["paid_amount"]),
        "balance": float(balance),
        "outstanding_balance": float(balance),
        "status": financials["status"],
        "is_overdue": financials["is_overdue"],
    }
