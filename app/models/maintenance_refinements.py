"""Add these columns to MaintenanceRequest and Property in app/models/ if not already present."""

# On MaintenanceRequest:
# priority = db.Column(db.String(20), default="Medium", nullable=False)
# assigned_caretaker_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
# resolved_at = db.Column(db.DateTime(timezone=True), nullable=True)

# On Property:
# caretaker_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
