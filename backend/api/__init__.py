"""FastAPI application, routes and dashboard serving."""

from backend.api.app import build_app
from backend.api.bootstrap import bootstrap
from backend.api.state import AppState, get_state, set_state

__all__ = ["build_app", "bootstrap", "AppState", "get_state", "set_state"]
