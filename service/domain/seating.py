"""Seating planner entry point; the implementation lives in card_trial."""
from .card_trial import (  # noqa: F401
    allocate_seats,
    compute_plan,
    retention_gate,
    configure_trial as configure_seating,
    read_layout as read_seating_plan,
    open_session as open_seating_session,
)
