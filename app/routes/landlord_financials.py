from datetime import date
from decimal import Decimal, InvalidOperation

from flask import Blueprint, abort, jsonify, request
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..financial import generate_schedule_invoices, invoice_balances, invoice_to_dict
from ..models import (
    ACTIVE_TENANCY,
    RENT_FREQUENCIES,
    Expense,
    Property,
    RentInvoice,
    RentPayment,
    RentSchedule,
    Tenancy,
)
from ..utils import current_user, error, json_body, parse_date, roles_required, to_int

bp = Blueprint("landlord_financials", __name__)
URL_PREFIX = "/api/landlord"
MAX_AMOUNT = Decimal("9999999999.99")
CENT = Decimal("0.01")


def _owned_property_or_404(property_id, landlord_id):
    prop = db.session.get(Property, property_id)
    if prop is None or prop.landlord_id != landlord_id:
        abort(404)
    return prop


def _owned_schedule_or_404(schedule_id, landlord_id):
    schedule = (
        RentSchedule.query.join(Tenancy)
        .join(Property)
        .filter(RentSchedule.id == schedule_id, Property.landlord_id == landlord_id)
        .first()
    )
    if schedule is None:
        abort(404)
    return schedule


def _owned_expense_or_404(expense_id, landlord_id):
    expense = db.session.get(Expense, expense_id)
    if expense is None or expense.landlord_id != landlord_id:
        abort(404)
    return expense


def _parse_amount(value):
    if isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
        rounded = amount.quantize(CENT)
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not amount.is_finite() or amount != rounded or amount <= 0 or amount > MAX_AMOUNT:
        return None
    return rounded


def _validate_schedule(data, existing=None):
    fields = {}
    clean = {}
    required = existing is None

    if required or "amount" in data:
        amount = _parse_amount(data.get("amount"))
        if amount is None:
            fields["amount"] = "Enter a positive amount with up to 2 decimal places."
        else:
            clean["amount"] = amount

    if required or "frequency" in data:
        frequency = data.get("frequency", "monthly")
        if frequency not in RENT_FREQUENCIES:
            fields["frequency"] = f"Must be one of: {', '.join(RENT_FREQUENCIES)}."
        else:
            clean["frequency"] = frequency

    if required or "start_date" in data:
        start_date = parse_date(data.get("start_date"))
        if start_date is None:
            fields["start_date"] = "Use the format YYYY-MM-DD."
        else:
            clean["start_date"] = start_date

    if required or "due_day" in data:
        due_day = to_int(data.get("due_day", 1))
        if due_day is None or not 1 <= due_day <= 28:
            fields["due_day"] = "Choose a day of the month from 1 to 28."
        else:
            clean["due_day"] = due_day

    if required or "end_date" in data:
        raw_end = data.get("end_date")
        end_date = None if raw_end in (None, "") else parse_date(raw_end)
        if raw_end not in (None, "") and end_date is None:
            fields["end_date"] = "Use the format YYYY-MM-DD or null."
        else:
            clean["end_date"] = end_date

    start_date = clean.get("start_date", existing.start_date if existing else None)
    end_date = clean.get("end_date", existing.end_date if existing else None)
    if start_date and end_date and end_date < start_date:
        fields["end_date"] = "The end date must be on or after the start date."

    return clean, fields


def _find_tenancy(data, prop, landlord_id):
    tenancy_id = to_int(data.get("tenancy_id")) if data.get("tenancy_id") is not None else None
    unit_id = to_int(data.get("unit_id")) if data.get("unit_id") is not None else None
    if data.get("tenancy_id") is not None and tenancy_id is None:
        return None, {"tenancy_id": "Choose a valid tenancy."}
    if data.get("unit_id") is not None and unit_id is None:
        return None, {"unit_id": "Choose a valid unit."}

    query = Tenancy.query.filter(
        Tenancy.property_id == prop.id,
        Tenancy.status.in_(ACTIVE_TENANCY),
    )
    if tenancy_id is not None:
        query = query.filter(Tenancy.id == tenancy_id)
    if unit_id is not None:
        query = query.filter(Tenancy.unit_id == unit_id)
    tenancies = query.all()

    if tenancy_id is not None and tenancies:
        return tenancies[0], {}
    if len(tenancies) == 1:
        return tenancies[0], {}
    if not tenancies:
        return None, {"property_id": "Choose a property with an active tenancy."}
    return None, {
        "tenancy_id": "This property has multiple active tenancies; provide tenancy_id or unit_id."
    }


def _landlord_invoice_query(landlord_id):
    return (
        RentInvoice.query.join(RentSchedule)
        .join(Tenancy)
        .join(Property)
        .filter(Property.landlord_id == landlord_id)
    )


def _invoices_with_balances(invoices, as_of=None):
    balances = invoice_balances(invoices, as_of)
    return [invoice_to_dict(row, balances[row.id]) for row in invoices]


def _date_range_from_args():
    start = parse_date(request.args.get("from"))
    end = parse_date(request.args.get("to"))
    fields = {}
    if start is None:
        fields["from"] = "Use the format YYYY-MM-DD."
    if end is None:
        fields["to"] = "Use the format YYYY-MM-DD."
    if start and end and end < start:
        fields["to"] = "The end date must be on or after the start date."
    if fields:
        return None, None, error("Please provide a valid date range.", 400, fields=fields)
    return start, end, None


@bp.get("/rent-schedules")
@roles_required("landlord")
def list_rent_schedules():
    schedules = (
        RentSchedule.query.join(Tenancy)
        .join(Property)
        .filter(Property.landlord_id == current_user().id)
        .order_by(RentSchedule.id.desc())
        .all()
    )
    return jsonify([schedule.to_dict() for schedule in schedules])


@bp.post("/rent-schedules")
@roles_required("landlord")
def create_rent_schedule():
    data = json_body()
    user = current_user()
    property_id = to_int(data.get("property_id"))
    fields = {}
    if property_id is None:
        fields["property_id"] = "Choose a property."
    if fields:
        return error("Please fix the highlighted fields.", 400, fields=fields)

    prop = _owned_property_or_404(property_id, user.id)
    tenancy, tenancy_fields = _find_tenancy(data, prop, user.id)
    clean, validation_fields = _validate_schedule(data)
    fields.update(tenancy_fields)
    fields.update(validation_fields)

    if fields:
        return error("Please fix the highlighted fields.", 400, fields=fields)
    if clean["end_date"] and clean["end_date"] < clean["start_date"]:
        return error(
            "Please fix the highlighted fields.",
            400,
            fields={"end_date": "The end date must be on or after the start date."},
        )

    if RentSchedule.query.filter(
        RentSchedule.tenancy_id == tenancy.id,
        RentSchedule.status != "ended",
    ).first():
        return error("This tenancy already has a current rent schedule.", 409)

    schedule = RentSchedule(tenancy_id=tenancy.id, **clean)
    db.session.add(schedule)
    db.session.commit()
    return jsonify(schedule.to_dict()), 201


@bp.patch("/rent-schedules/<int:schedule_id>")
@roles_required("landlord")
def update_rent_schedule(schedule_id):
    schedule = _owned_schedule_or_404(schedule_id, current_user().id)
    data = json_body()
    clean, fields = _validate_schedule(data, schedule)
    status = data.get("status", schedule.status)
    if status not in ("active", "paused", "ended"):
        fields["status"] = "Must be active, paused, or ended."
    if fields:
        return error("Please fix the highlighted fields.", 400, fields=fields)

    if "start_date" in clean and clean["start_date"] != schedule.start_date:
        if schedule.invoices:
            return error(
                "The start date cannot change after invoices have been issued.",
                409,
                fields={"start_date": "Create a new schedule to change the billing anchor."},
            )
    for key, value in clean.items():
        setattr(schedule, key, value)
    schedule.status = status
    db.session.commit()
    return jsonify(schedule.to_dict())


@bp.delete("/rent-schedules/<int:schedule_id>")
@roles_required("landlord")
def delete_rent_schedule(schedule_id):
    schedule = _owned_schedule_or_404(schedule_id, current_user().id)
    if schedule.invoices:
        return error("A schedule with issued invoices cannot be deleted.", 409)
    db.session.delete(schedule)
    db.session.commit()
    return "", 204


@bp.post("/rent-schedules/<int:schedule_id>/generate-invoices")
@roles_required("landlord")
def generate_rent_invoices(schedule_id):
    schedule = _owned_schedule_or_404(schedule_id, current_user().id)
    if schedule.status != "active":
        return error("Invoices can only be generated for an active schedule.", 409)

    data = json_body()
    through_date = date.today() if "through_date" not in data else parse_date(data["through_date"])
    if through_date is None:
        return error(
            "Use the format YYYY-MM-DD.",
            400,
            fields={"through_date": "Use the format YYYY-MM-DD."},
        )

    generated = generate_schedule_invoices(schedule, through_date)
    if generated:
        db.session.add_all(generated)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            generated_periods = {(row.period_start, row.period_end) for row in generated}
            existing_periods = {
                (row.period_start, row.period_end)
                for row in RentInvoice.query.filter(
                    RentInvoice.schedule_id == schedule.id,
                    RentInvoice.period_start.in_([period[0] for period in generated_periods]),
                ).all()
            }
            if not generated_periods.issubset(existing_periods):
                raise
            generated = []

    invoices = _landlord_invoice_query(current_user().id).all()
    response_rows = [
        row for row in invoices
        if row.schedule_id == schedule.id and row.period_start <= through_date
    ]
    response_rows.sort(key=lambda row: (row.period_start, row.id))
    return jsonify({
        "created": len(generated),
        "invoices": _invoices_with_balances(response_rows),
    })


@bp.get("/invoices")
@roles_required("landlord")
def list_rent_invoices():
    user_id = current_user().id
    invoices = _landlord_invoice_query(user_id).order_by(
        RentInvoice.issue_date.desc(), RentInvoice.id.desc()
    ).all()
    rows = _invoices_with_balances(invoices)

    property_id = request.args.get("property_id", type=int)
    status = request.args.get("status")
    start = parse_date(request.args.get("from")) if request.args.get("from") else None
    end = parse_date(request.args.get("to")) if request.args.get("to") else None
    if request.args.get("from") and start is None:
        return error("Use the format YYYY-MM-DD.", 400, fields={"from": "Invalid date."})
    if request.args.get("to") and end is None:
        return error("Use the format YYYY-MM-DD.", 400, fields={"to": "Invalid date."})
    if start and end and end < start:
        return error("The end date must be on or after the start date.", 400)
    if property_id is not None:
        rows = [row for row in rows if row["property"] == property_id]
    if status:
        rows = [row for row in rows if row["status"] == status]
    if start:
        rows = [row for row in rows if row["issue_date"] >= start.isoformat()]
    if end:
        rows = [row for row in rows if row["issue_date"] <= end.isoformat()]
    return jsonify(rows)


@bp.get("/invoices/<int:invoice_id>")
@roles_required("landlord")
def get_rent_invoice(invoice_id):
    invoice = (
        _landlord_invoice_query(current_user().id)
        .filter(RentInvoice.id == invoice_id)
        .first()
    )
    if invoice is None:
        abort(404)
    related = _landlord_invoice_query(current_user().id).filter(
        RentSchedule.tenancy_id == invoice.schedule.tenancy_id
    ).all()
    balances = invoice_balances(related)
    return jsonify(invoice_to_dict(invoice, balances[invoice.id]))


@bp.get("/expenses")
@roles_required("landlord")
def list_expenses():
    expenses = Expense.query.filter_by(landlord_id=current_user().id).order_by(
        Expense.expense_date.desc(), Expense.id.desc()
    ).all()
    return jsonify([expense.to_dict() for expense in expenses])


@bp.post("/expenses")
@roles_required("landlord")
def create_expense():
    data = json_body()
    user = current_user()
    fields = {}
    property_id = None
    if data.get("property_id") not in (None, ""):
        property_id = to_int(data.get("property_id"))
        if property_id is None:
            fields["property_id"] = "Choose a valid property or null."
        else:
            _owned_property_or_404(property_id, user.id)

    category = str(data.get("category") or "").strip()
    if not category or len(category) > 80:
        fields["category"] = "Enter a category of 1 to 80 characters."
    amount = _parse_amount(data.get("amount"))
    if amount is None:
        fields["amount"] = "Enter a positive amount with up to 2 decimal places."
    expense_date = parse_date(data.get("expense_date"))
    if expense_date is None:
        fields["expense_date"] = "Use the format YYYY-MM-DD."
    description = str(data.get("description") or "").strip()
    if fields:
        return error("Please fix the highlighted fields.", 400, fields=fields)

    expense = Expense(
        landlord_id=user.id,
        property_id=property_id,
        category=category,
        amount=amount,
        expense_date=expense_date,
        description=description,
    )
    db.session.add(expense)
    db.session.commit()
    return jsonify(expense.to_dict()), 201


@bp.patch("/expenses/<int:expense_id>")
@roles_required("landlord")
def update_expense(expense_id):
    expense = _owned_expense_or_404(expense_id, current_user().id)
    data = json_body()
    fields = {}
    if "property_id" in data:
        property_id = data["property_id"]
        if property_id in (None, ""):
            expense.property_id = None
        else:
            property_id = to_int(property_id)
            if property_id is None:
                fields["property_id"] = "Choose a valid property or null."
            else:
                _owned_property_or_404(property_id, current_user().id)
                expense.property_id = property_id
    if "category" in data:
        category = str(data["category"] or "").strip()
        if not category or len(category) > 80:
            fields["category"] = "Enter a category of 1 to 80 characters."
        else:
            expense.category = category
    if "amount" in data:
        amount = _parse_amount(data["amount"])
        if amount is None:
            fields["amount"] = "Enter a positive amount with up to 2 decimal places."
        else:
            expense.amount = amount
    if "expense_date" in data:
        expense_date = parse_date(data["expense_date"])
        if expense_date is None:
            fields["expense_date"] = "Use the format YYYY-MM-DD."
        else:
            expense.expense_date = expense_date
    if "description" in data:
        expense.description = str(data["description"] or "").strip()
    if fields:
        db.session.rollback()
        return error("Please fix the highlighted fields.", 400, fields=fields)
    db.session.commit()
    return jsonify(expense.to_dict())


@bp.delete("/expenses/<int:expense_id>")
@roles_required("landlord")
def delete_expense(expense_id):
    expense = _owned_expense_or_404(expense_id, current_user().id)
    db.session.delete(expense)
    db.session.commit()
    return "", 204


@bp.get("/financial-report")
@roles_required("landlord")
def financial_report():
    start, end, range_error = _date_range_from_args()
    if range_error:
        return range_error
    user_id = current_user().id
    property_id = request.args.get("property_id", type=int)
    if property_id is not None:
        _owned_property_or_404(property_id, user_id)

    invoices = _landlord_invoice_query(user_id).all()
    if property_id is not None:
        invoices = [
            row for row in invoices
            if row.schedule.tenancy.property_id == property_id
        ]
    invoice_rows = _invoices_with_balances(invoices)
    report_invoices = [
        (invoice, row)
        for invoice, row in zip(invoices, invoice_rows)
        if start <= invoice.issue_date <= end
    ]

    payment_query = (
        RentPayment.query.join(Tenancy)
        .join(Property)
        .filter(
            Property.landlord_id == user_id,
            RentPayment.status == "paid",
            RentPayment.paid_on >= start,
            RentPayment.paid_on <= end,
        )
    )
    if property_id is not None:
        payment_query = payment_query.filter(Tenancy.property_id == property_id)
    collected = sum((Decimal(payment.amount) for payment in payment_query.all()), Decimal("0.00"))

    expense_query = Expense.query.filter(
        Expense.landlord_id == user_id,
        Expense.expense_date >= start,
        Expense.expense_date <= end,
    )
    if property_id is not None:
        expense_query = expense_query.filter(Expense.property_id == property_id)
    expenses = expense_query.all()

    invoiced = sum(
        (Decimal(row["amount"]) for _, row in report_invoices), Decimal("0.00")
    )
    outstanding = sum(
        (Decimal(row["balance"]) for _, row in report_invoices), Decimal("0.00")
    )
    overdue = sum(
        (
            Decimal(row["balance"])
            for _, row in report_invoices
            if row["is_overdue"]
        ),
        Decimal("0.00"),
    )
    expense_total = sum(
        (Decimal(expense.amount) for expense in expenses), Decimal("0.00")
    )

    return jsonify({
        "from": start.isoformat(),
        "to": end.isoformat(),
        "total_invoiced": float(invoiced),
        "total_collected": float(collected),
        "outstanding_balance": float(outstanding),
        "overdue_balance": float(overdue),
        "total_expenses": float(expense_total),
        "net_income": float(collected - expense_total),
    })
