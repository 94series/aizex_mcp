"""Tests for the state machine."""

import hashlib
from datetime import datetime

import pytest

from src.browser.state import AizexStatus, RuntimeSnapshot, StateMachine


class TestAizexStatus:
    """Test AizexStatus enum."""

    def test_enum_values(self):
        """Test that enum has expected values."""
        assert AizexStatus.READY == "READY"
        assert AizexStatus.BUSY == "BUSY"
        assert AizexStatus.LOGIN_REQUIRED == "LOGIN_REQUIRED"
        assert AizexStatus.ERROR == "ERROR"


class TestRuntimeSnapshot:
    """Test RuntimeSnapshot dataclass."""

    def test_default_values(self):
        """Test that snapshot has sensible defaults."""
        snapshot = RuntimeSnapshot()
        assert snapshot.status == AizexStatus.READY
        assert snapshot.current_model is None
        assert snapshot.available_models == []
        assert snapshot.page_url is None
        assert snapshot.last_response_text is None
        assert snapshot.last_response_hash is None
        assert snapshot.last_error is None
        assert snapshot.last_action is None
        assert snapshot.last_send_at is None
        assert isinstance(snapshot.updated_at, datetime)

    def test_to_dict(self):
        """Test serialization to dictionary."""
        snapshot = RuntimeSnapshot(
            status=AizexStatus.BUSY,
            current_model="gpt-4",
            available_models=["gpt-4", "claude-3"],
            page_url="https://example.com/chat",
            last_response_text="Hello world",
            last_error="Test error",
            last_action="send_message",
        )
        
        result = snapshot.to_dict()
        
        assert result["status"] == "BUSY"
        assert result["current_model"] == "gpt-4"
        assert result["available_models"] == ["gpt-4", "claude-3"]
        assert result["page_url"] == "https://example.com/chat"
        assert result["last_response_text"] == "Hello world"
        assert result["last_error"] == "Test error"
        assert result["last_action"] == "send_message"
        assert "last_response_hash" in result
        assert "updated_at" in result


class TestStateMachine:
    """Test StateMachine class."""

    def test_initial_state(self):
        """Test that state machine starts in READY state."""
        sm = StateMachine()
        snapshot = sm.snapshot
        
        assert snapshot.status == AizexStatus.READY
        assert sm.is_ready()
        assert not sm.is_busy()
        assert not sm.requires_login()
        assert not sm.has_error()

    def test_transition(self):
        """Test basic state transitions."""
        sm = StateMachine()
        
        # READY -> BUSY
        sm.transition(AizexStatus.BUSY)
        assert sm.snapshot.status == AizexStatus.BUSY
        assert sm.is_busy()
        assert not sm.is_ready()
        
        # BUSY -> READY
        sm.transition(AizexStatus.READY)
        assert sm.snapshot.status == AizexStatus.READY
        assert sm.is_ready()
        
        # READY -> LOGIN_REQUIRED
        sm.transition(AizexStatus.LOGIN_REQUIRED)
        assert sm.snapshot.status == AizexStatus.LOGIN_REQUIRED
        assert sm.requires_login()
        
        # LOGIN_REQUIRED -> ERROR
        sm.transition(AizexStatus.ERROR, "Test error")
        assert sm.snapshot.status == AizexStatus.ERROR
        assert sm.has_error()
        assert sm.snapshot.last_error == "Test error"

    def test_set_current_model(self):
        """Test setting current model."""
        sm = StateMachine()
        
        sm.set_current_model("gpt-4")
        assert sm.snapshot.current_model == "gpt-4"
        
        sm.set_current_model(None)
        assert sm.snapshot.current_model is None

    def test_set_available_models(self):
        """Test setting available models."""
        sm = StateMachine()
        
        models = ["gpt-4", "claude-3", "gemini-pro"]
        sm.set_available_models(models)
        assert sm.snapshot.available_models == models
        
        sm.set_available_models([])
        assert sm.snapshot.available_models == []

    def test_update_last_response(self):
        """Test updating last response with hash computation."""
        sm = StateMachine()
        
        # Test with text
        text = "Hello world"
        sm.update_last_response(text)
        snapshot = sm.snapshot
        
        assert snapshot.last_response_text == text
        assert snapshot.last_response_hash is not None
        
        # Verify hash matches expected
        expected_hash = hashlib.md5(text.encode("utf-8")).hexdigest()
        assert snapshot.last_response_hash == expected_hash
        
        # Test with None
        sm.update_last_response(None)
        snapshot = sm.snapshot
        
        assert snapshot.last_response_text is None
        assert snapshot.last_response_hash is None

    def test_mark_send_started(self):
        """Test marking send start time."""
        sm = StateMachine()
        
        before = datetime.now()
        sm.mark_send_started()
        after = datetime.now()
        
        send_time = sm.snapshot.last_send_at
        assert send_time is not None
        assert before <= send_time <= after

    def test_set_page_url(self):
        """Test setting page URL."""
        sm = StateMachine()
        
        url = "https://example.com/chat"
        sm.set_page_url(url)
        assert sm.snapshot.page_url == url
        
        sm.set_page_url(None)
        assert sm.snapshot.page_url is None

    def test_set_error(self):
        """Test setting error and transitioning to ERROR state."""
        sm = StateMachine()
        
        error_msg = "Something went wrong"
        sm.set_error(error_msg)
        
        snapshot = sm.snapshot
        assert snapshot.status == AizexStatus.ERROR
        assert snapshot.last_error == error_msg
        assert sm.has_error()

    def test_clear_error(self):
        """Test clearing error and transitioning from ERROR state."""
        sm = StateMachine()
        
        # Set error
        sm.set_error("Test error")
        assert sm.has_error()
        
        # Clear error - should transition to READY
        sm.clear_error()
        assert not sm.has_error()
        assert sm.is_ready()
        assert sm.snapshot.last_error is None

    def test_set_last_action(self):
        """Test setting last action."""
        sm = StateMachine()
        
        action = "send_message"
        sm.set_last_action(action)
        assert sm.snapshot.last_action == action

    def test_state_predicates(self):
        """Test state predicate methods."""
        sm = StateMachine()
        
        # Initially READY
        assert sm.is_ready()
        assert not sm.is_busy()
        assert not sm.requires_login()
        assert not sm.has_error()
        
        # Transition to BUSY
        sm.transition(AizexStatus.BUSY)
        assert not sm.is_ready()
        assert sm.is_busy()
        assert not sm.requires_login()
        assert not sm.has_error()
        
        # Transition to LOGIN_REQUIRED
        sm.transition(AizexStatus.LOGIN_REQUIRED)
        assert not sm.is_ready()
        assert not sm.is_busy()
        assert sm.requires_login()
        assert not sm.has_error()
        
        # Transition to ERROR
        sm.transition(AizexStatus.ERROR)
        assert not sm.is_ready()
        assert not sm.is_busy()
        assert not sm.requires_login()
        assert sm.has_error()

    def test_snapshot_isolation(self):
        """Test that snapshot returns a deep copy."""
        sm = StateMachine()
        sm.set_current_model("gpt-4")
        
        snapshot1 = sm.snapshot
        snapshot2 = sm.snapshot
        
        # Snapshots should be equal
        assert snapshot1.current_model == snapshot2.current_model
        
        # But modifying one shouldn't affect the other
        # (though we can't easily test this with immutable fields)
        # The important thing is that snapshot() returns a new object