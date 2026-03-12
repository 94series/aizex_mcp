"""State machine and runtime snapshot for Aizex MCP."""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class AizexStatus(str, Enum):
    """Status of the Aizex browser automation."""

    READY = "READY"
    BUSY = "BUSY"
    LOGIN_REQUIRED = "LOGIN_REQUIRED"
    ERROR = "ERROR"


@dataclass
class RuntimeSnapshot:
    """Snapshot of the current runtime state."""

    status: AizexStatus = AizexStatus.READY
    current_model: Optional[str] = None
    available_models: list[str] = field(default_factory=list)
    page_url: Optional[str] = None
    last_response_text: Optional[str] = None
    last_response_hash: Optional[str] = None
    last_error: Optional[str] = None
    last_action: Optional[str] = None
    last_send_at: Optional[datetime] = None
    updated_at: datetime = field(default_factory=datetime.now)

    def to_dict(self) -> dict:
        """Convert snapshot to dictionary for serialization."""
        return {
            "status": self.status.value,
            "current_model": self.current_model,
            "available_models": self.available_models,
            "page_url": self.page_url,
            "last_response_text": self.last_response_text,
            "last_response_hash": self.last_response_hash,
            "last_error": self.last_error,
            "last_action": self.last_action,
            "last_send_at": self.last_send_at.isoformat() if self.last_send_at else None,
            "updated_at": self.updated_at.isoformat(),
        }


class StateMachine:
    """Manages state transitions and maintains runtime snapshot."""

    def __init__(self) -> None:
        self._snapshot = RuntimeSnapshot()

    @property
    def snapshot(self) -> RuntimeSnapshot:
        """Return a copy of the current snapshot."""
        import copy
        return copy.deepcopy(self._snapshot)

    def get_snapshot(self) -> RuntimeSnapshot:
        """Explicit method to get snapshot copy."""
        return self.snapshot

    @property
    def status(self) -> AizexStatus:
        """Current status."""
        return self._snapshot.status

    def transition(self, new_status: AizexStatus, reason: Optional[str] = None) -> None:
        """Transition to a new status."""
        old_status = self._snapshot.status
        self._snapshot.status = new_status
        self._snapshot.updated_at = datetime.now()
        
        if reason and new_status == AizexStatus.ERROR:
            self._snapshot.last_error = reason
        elif new_status != AizexStatus.ERROR:
            self._snapshot.last_error = None

    def transition_to(self, new_status: AizexStatus, reason: Optional[str] = None) -> None:
        """Alias for transition() - used by auth/actions/service layers."""
        self.transition(new_status, reason)

    def set_current_model(self, model_name: Optional[str]) -> None:
        """Update the current model."""
        self._snapshot.current_model = model_name
        self._snapshot.updated_at = datetime.now()

    def set_available_models(self, models: list[str]) -> None:
        """Update the list of available models."""
        self._snapshot.available_models = models
        self._snapshot.updated_at = datetime.now()

    def update_last_response(self, text: Optional[str]) -> None:
        """Update the last response text and compute its hash."""
        self._snapshot.last_response_text = text
        if text:
            # Compute a simple hash for change detection
            hash_obj = hashlib.md5(text.encode("utf-8"))
            self._snapshot.last_response_hash = hash_obj.hexdigest()
        else:
            self._snapshot.last_response_hash = None
        self._snapshot.updated_at = datetime.now()

    def mark_send_started(self) -> None:
        """Mark that a message send has started."""
        self._snapshot.last_send_at = datetime.now()
        self._snapshot.updated_at = datetime.now()

    def set_page_url(self, url: Optional[str]) -> None:
        """Update the current page URL."""
        self._snapshot.page_url = url
        self._snapshot.updated_at = datetime.now()

    def set_error(self, error_message: str) -> None:
        """Set an error message and transition to ERROR state."""
        self._snapshot.last_error = error_message
        self.transition(AizexStatus.ERROR, error_message)

    def clear_error(self) -> None:
        """Clear the error message."""
        self._snapshot.last_error = None
        if self._snapshot.status == AizexStatus.ERROR:
            self.transition(AizexStatus.READY)

    def set_last_action(self, action_name: str) -> None:
        """Update the last action performed."""
        self._snapshot.last_action = action_name
        self._snapshot.updated_at = datetime.now()

    def is_ready(self) -> bool:
        """Check if the system is in READY state."""
        return self._snapshot.status == AizexStatus.READY

    def is_busy(self) -> bool:
        """Check if the system is in BUSY state."""
        return self._snapshot.status == AizexStatus.BUSY

    def requires_login(self) -> bool:
        """Check if the system requires login."""
        return self._snapshot.status == AizexStatus.LOGIN_REQUIRED

    def has_error(self) -> bool:
        """Check if the system is in ERROR state."""
        return self._snapshot.status == AizexStatus.ERROR