"""OWNER: Member 6 (Lynn). Maintenance requests, priorities, caretaker assignment, announcements & reporting."""
from datetime import datetime, timezone
from flask import Blueprint, abort, jsonify, request
from email_service import send_email
from ..extensions import db
from ..models import (
    MAINTENANCE_CATEGORIES,
    MAINTENANCE_STATUSES,
    MaintenancePhoto,
    MaintenanceRequest,
    Property,
    Tenancy,
    User,
)
from ..uploads import is_valid_image_url
from ..utils import active_tenancy_for, current_user, error, json_body, notify, roles_required

bp = Blueprint("maintenance", __name__)
URL_PREFIX = "/api"

MAX_PHOTOS = 4
MAINTENANCE_PRIORITIES = ("Low", "Medium", "High", "Urgent")
ALLOWED_TRANSITIONS = {
    "Pending": {"Pending", "In progress", "in_progress", "Rejected", "rejected"},
    "Pending".lower(): {"pending", "in_progress", "in progress", "rejected"},
    "In progress": {"In progress", "in_progress", "Resolved", "resolved", "Pending", "pending", "Rejected", "rejected"},
    "in_progress": {"in_progress", "In progress", "resolved", "Resolved", "pending", "Pending", "rejected", "Rejected"},
    "Resolved": {"Resolved", "resolved", "In progress", "in_progress"},
    "resolved": {"resolved", "Resolved", "in_progress", "In progress"},
    "Rejected": {"Rejected", "rejected", "Pending", "pending"},
    "rejected": {"rejected", "Rejected", "pending", "Pending"},
}


def _now_utc():
    return datetime.now(timezone.utc)


def _can_transition(current_status, next_status):
    if current_status == next_status:
        return True
    allowed = ALLOWED_TRANSITIONS.get(current_status) or ALLOWED_TRANSITIONS.get((current_status or "").lower()) or set()
    return next_status in allowed or (next_status or "").lower() in {a.lower() for a in allowed}


def _serialize_request(row: MaintenanceRequest):
    data = row.to_dict() if hasattr(row, "to_dict") else {
        "id": row.id,
        "tenancy_id": row.tenancy_id,
        "category": row.category,
        "description": row.description,
        "status": row.status,
        "photo_urls": [p.file_url for p in getattr(row, "photos", [])],
    }
    data.setdefault("priority", getattr(row, "priority", None) or "Medium")
    data.setdefault("assigned_caretaker_id", getattr(row, "assigned_caretaker_id", None))
    data.setdefault("property_name", getattr(getattr(getattr(row, "tenancy", None), "property", None), "name", None))
    data.setdefault("tenant_name", getattr(getattr(getattr(row, "tenancy", None), "tenant", None), "full_name", None))
    return data


def _landlord_request_or_404(request_id, user):
    row = db.get_or_404(MaintenanceRequest, request_id)
    if row.tenancy.property.landlord_id != user.id:
        abort(404)
    return row


def _caretaker_owns_request(row: MaintenanceRequest, user):
    assigned_id = getattr(row, "assigned_caretaker_id", None)
    if assigned_id == user.id:
        return True
    prop = getattr(getattr(row, "tenancy", None), "property", None)
    return getattr(prop, "caretaker_id", None) == user.id


# ---------- tenant side ----------
@bp.post("/tenant/maintenance")
@roles_required("tenant")
def create_request():
    user = current_user()
    tenancy = active_tenancy_for(user)
    if tenancy is None:
        return error("You need an active tenancy before you can report an issue.", 400)

    data = json_body()
    category = data.get("category")
    priority = data.get("priority") or "Medium"
    description = str(data.get("description") or "").strip()
    photo_urls = data.get("photo_urls") or []

    fields = {}
    if category not in MAINTENANCE_CATEGORIES:
        fields["category"] = f"Choose one of: {', '.join(MAINTENANCE_CATEGORIES)}."
    if priority not in MAINTENANCE_PRIORITIES:
        fields["priority"] = f"Choose one of: {', '.join(MAINTENANCE_PRIORITIES)}."
    if len(description) < 15:
        fields["description"] = "Describe the problem in at least 15 characters."
    if not isinstance(photo_urls, list) or len(photo_urls) > MAX_PHOTOS:
        fields["photo_urls"] = f"Send a list of at most {MAX_PHOTOS} photo links."
    elif not all(is_valid_image_url(url) for url in photo_urls):
        fields["photo_urls"] = "Upload each photo first and use the links you get back."
    if fields:
        return error("Please fix the highlighted fields.", 400, fields=fields)

    request_row = MaintenanceRequest(tenancy_id=tenancy.id, category=category, description=description)
    if hasattr(request_row, "priority"):
        request_row.priority = priority
    for url in photo_urls:
        request_row.photos.append(MaintenancePhoto(file_url=str(url)))
    db.session.add(request_row)
    db.session.commit()

    landlord = tenancy.property.landlord
    notify(
        landlord,
        f"New maintenance request: {category} ({priority})",
        f"{user.full_name} reported a {priority.lower()} priority issue at "
        f"{tenancy.property.name}:

{description}",
    )

    landlord_email = getattr(landlord, "email", None)
    if landlord_email:
        send_email(
            to_email=landlord_email,
            subject=f"Cribsy - New Maintenance Request: {category} [{priority}]",
            html_content=f"""
                <h2>New Maintenance Request</h2>
                <p>Hello {landlord.full_name},</p>
                <p>A tenant has submitted a maintenance request.</p>
                <p><strong>Tenant:</strong> {user.full_name}</p>
                <p><strong>Property:</strong> {tenancy.property.name}</p>
                <p><strong>Category:</strong> {category}</p>
                <p><strong>Priority:</strong> {priority}</p>
                <p><strong>Description:</strong> {description}</p>
            """,
        )

    payload = _serialize_request(request_row)
    payload["priority"] = priority
    return jsonify(payload), 201


@bp.get("/tenant/maintenance")
@roles_required("tenant")
def my_requests():
    rows = (
        MaintenanceRequest.query.join(Tenancy)
        .filter(Tenancy.tenant_id == current_user().id)
        .order_by(MaintenanceRequest.id.desc())
        .all()
    )
    return jsonify([_serialize_request(r) for r in rows])


@bp.get("/tenant/maintenance/<int:request_id>")
@roles_required("tenant")
def my_request_details(request_id):
    row = db.get_or_404(MaintenanceRequest, request_id)
    if row.tenancy.tenant_id != current_user().id:
        abort(404)
    return jsonify(_serialize_request(row))


# ---------- landlord & caretaker side ----------
@bp.get("/landlord/maintenance")
@roles_required("landlord", "caretaker")
def landlord_requests():
    user = current_user()
    role = (getattr(user, "role", "") or "").lower()

    query = MaintenanceRequest.query.join(Tenancy).join(Property, Tenancy.property_id == Property.id)
    if role == "landlord":
        query = query.filter(Property.landlord_id == user.id)
    elif role == "caretaker":
        if hasattr(MaintenanceRequest, "assigned_caretaker_id") and hasattr(Property, "caretaker_id"):
            query = query.filter(
                db.or_(
                    MaintenanceRequest.assigned_caretaker_id == user.id,
                    Property.caretaker_id == user.id,
                )
            )
        elif hasattr(Property, "caretaker_id"):
            query = query.filter(Property.caretaker_id == user.id)
        else:
            return jsonify([])

    status = request.args.get("status")
    category = request.args.get("category")
    if status:
        query = query.filter(MaintenanceRequest.status == status)
    if category:
        query = query.filter(MaintenanceRequest.category == category)

    return jsonify([_serialize_request(r) for r in query.order_by(MaintenanceRequest.id.desc()).all()])


@bp.get("/landlord/maintenance/<int:request_id>")
@roles_required("landlord", "caretaker")
def landlord_request_details(request_id):
    user = current_user()
    role = (getattr(user, "role", "") or "").lower()
    row = db.get_or_404(MaintenanceRequest, request_id)
    if role == "landlord" and row.tenancy.property.landlord_id != user.id:
        abort(404)
    if role == "caretaker" and not _caretaker_owns_request(row, user):
        abort(404)
    return jsonify(_serialize_request(row))


@bp.patch("/landlord/maintenance/<int:request_id>")
@roles_required("landlord", "caretaker")
def update_request_status(request_id):
    user = current_user()
    role = (getattr(user, "role", "") or "").lower()
    row = db.get_or_404(MaintenanceRequest, request_id)

    if role == "landlord" and row.tenancy.property.landlord_id != user.id:
        abort(404)
    if role == "caretaker" and not _caretaker_owns_request(row, user):
        abort(404)

    body = json_body()
    status = body.get("status")
    if status not in MAINTENANCE_STATUSES:
        return error(f"Status must be one of: {', '.join(MAINTENANCE_STATUSES)}.", 400)
    if role == "caretaker" and str(status).lower() == "rejected":
        return error("Caretakers cannot reject maintenance requests.", 403)
    if not _can_transition(row.status, status):
        return error(f"Cannot transition status from {row.status} to {status}.", 409)

    row.status = status
    if hasattr(row, "updated_at"):
        row.updated_at = _now_utc()
    if str(status).lower() == "resolved" and hasattr(row, "resolved_at"):
        row.resolved_at = _now_utc()
    db.session.commit()

    tenant = row.tenancy.tenant
    notify(
        tenant,
        "Your maintenance request was updated",
        f"Your {row.category} request at "
        f"{row.tenancy.property.name} is now: "
        f"{str(status).replace('_', ' ')}.",
    )

    tenant_email = getattr(tenant, "email", None)
    if tenant_email:
        send_email(
            to_email=tenant_email,
            subject="Cribsy - Maintenance Request Update",
            html_content=f"""
                <h2>Maintenance Request Update</h2>
                <p>Hello {tenant.full_name},</p>
                <p>Your maintenance request has been updated.</p>
                <p><strong>Property:</strong> {row.tenancy.property.name}</p>
                <p><strong>Category:</strong> {row.category}</p>
                <p><strong>New status:</strong> {str(row.status).replace('_', ' ')}</p>
                <p>Thank you for using Cribsy!</p>
            """,
        )

    return jsonify(_serialize_request(row))


@bp.patch("/landlord/maintenance/<int:request_id>/assign")
@roles_required("landlord")
def assign_caretaker(request_id):
    user = current_user()
    row = _landlord_request_or_404(request_id, user)
    body = json_body()
    caretaker_id = body.get("caretaker_id")

    caretaker = None
    if caretaker_id is not None:
        caretaker = User.query.get(caretaker_id)
        if not caretaker or (getattr(caretaker, "role", "") or "").lower() != "caretaker":
            return error("Selected user is not a valid caretaker.", 400)

    if hasattr(row, "assigned_caretaker_id"):
        row.assigned_caretaker_id = caretaker.id if caretaker else None
    prop = row.tenancy.property
    if caretaker and hasattr(prop, "caretaker_id"):
        prop.caretaker_id = caretaker.id
    db.session.commit()

    if caretaker:
        notify(
            caretaker,
            f"Assigned maintenance request: {row.category}",
            f"You have been assigned request #{row.id} at {prop.name}: {row.description}",
        )

    payload = _serialize_request(row)
    payload["assigned_caretaker_id"] = caretaker.id if caretaker else None
    return jsonify(payload)


# ---------- caretaker accounts & property assignment ----------
@bp.get("/landlord/caretakers")
@roles_required("landlord")
def list_caretakers():
    user = current_user()
    caretaker_users = User.query.filter(db.func.lower(User.role) == "caretaker").all()
    owned_props = Property.query.filter_by(landlord_id=user.id).all()
    prop_map = {}
    for p in owned_props:
        cid = getattr(p, "caretaker_id", None)
        if cid:
            prop_map.setdefault(cid, []).append({"id": p.id, "name": p.name})

    return jsonify([
        {
            "id": c.id,
            "full_name": c.full_name,
            "email": getattr(c, "email", None),
            "role": c.role,
            "properties": prop_map.get(c.id, []),
        }
        for c in caretaker_users
    ])


@bp.post("/landlord/caretakers/assign-property")
@roles_required("landlord")
def assign_property_to_caretaker():
    user = current_user()
    body = json_body()
    caretaker_id = body.get("caretaker_id")
    property_id = body.get("property_id")

    caretaker = User.query.get(caretaker_id)
    if not caretaker or (getattr(caretaker, "role", "") or "").lower() != "caretaker":
        return error("Caretaker account not found.", 404)

    prop = Property.query.filter_by(id=property_id, landlord_id=user.id).first()
    if not prop:
        return error("Property not found for this landlord.", 404)

    if not hasattr(prop, "caretaker_id"):
        return error("Property model does not support caretaker_id yet.", 400)

    prop.caretaker_id = caretaker.id
    db.session.commit()

    notify(
        caretaker,
        f"Assigned property: {prop.name}",
        f"{user.full_name} assigned you as caretaker for {prop.name}.",
    )
    return jsonify({"property_id": prop.id, "property_name": prop.name, "caretaker_id": caretaker.id})


# ---------- announcements & operational reporting ----------
@bp.post("/landlord/announcements")
@roles_required("landlord")
def post_announcement():
    user = current_user()
    body = json_body()
    title = str(body.get("title") or "").strip()
    message = str(body.get("message") or "").strip()
    property_id = body.get("property_id")

    if not title or not message:
        return error("Title and message are required.", 400)

    props_query = Property.query.filter_by(landlord_id=user.id)
    if property_id:
        props_query = props_query.filter_by(id=property_id)
    props = props_query.all()

    notified_count = 0
    for prop in props:
        for ten in getattr(prop, "tenancies", []):
            if getattr(ten, "is_active", True) and getattr(ten, "tenant", None):
                notify(ten.tenant, f"Announcement: {title}", f"{prop.name} — {message}")
                notified_count += 1
        caretaker_id = getattr(prop, "caretaker_id", None)
        if caretaker_id:
            ct = User.query.get(caretaker_id)
            if ct:
                notify(ct, f"Announcement: {title}", f"{prop.name} — {message}")
                notified_count += 1

    return jsonify({"title": title, "message": message, "notified_recipients": notified_count}), 201


@bp.get("/landlord/maintenance/report")
@roles_required("landlord")
def maintenance_report():
    user = current_user()
    rows = (
        MaintenanceRequest.query.join(Tenancy)
        .join(Property, Tenancy.property_id == Property.id)
        .filter(Property.landlord_id == user.id)
        .all()
    )
    by_status = {}
    by_category = {}
    by_property = {}

    for r in rows:
        by_status[r.status] = by_status.get(r.status, 0) + 1
        by_category[r.category] = by_category.get(r.category, 0) + 1
        prop_name = r.tenancy.property.name
        by_property[prop_name] = by_property.get(prop_name, 0) + 1

    return jsonify({
        "total_requests": len(rows),
        "by_status": by_status,
        "by_category": by_category,
        "by_property": by_property,
    })
