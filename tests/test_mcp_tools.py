"""Tests for MCP tools using in-memory testing."""

import pytest
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from src.mcp_server.server import mcp, app_lifespan
from src.core.settings import Settings
from src.browser.state import StateMachine, AizexStatus
from src.browser.selectors import SelectorManager
from src.browser.engine import BrowserEngine
from src.browser.auth import LoginManager
from src.browser.actions import BrowserActions
from src.browser.service import AizexService


@pytest.fixture
async def mock_service():
    """Create a mock AizexService for testing."""
    # Create mock components
    settings = MagicMock(spec=Settings)
    # Mock ensure_directories to avoid file system operations
    settings.ensure_directories = MagicMock()
    settings.selector_file = Path("/tmp/test_selectors.yaml")
    # Add username and password attributes for SessionRecovery
    settings.username = "test@example.com"
    settings.password = "testpassword"
    
    selectors = MagicMock(spec=SelectorManager)
    state = MagicMock(spec=StateMachine)
    state.status = AizexStatus.READY
    state.snapshot = MagicMock(last_error=None)
    
    engine = AsyncMock(spec=BrowserEngine)
    auth = AsyncMock(spec=LoginManager)
    actions = AsyncMock(spec=BrowserActions)
    
    # Create service with mocks
    service = AizexService(settings, selectors, engine, auth, actions, state)
    
    # Mock methods
    service.startup = AsyncMock()
    service.shutdown = AsyncMock()
    service.health = AsyncMock()
    service.new_chat = AsyncMock()
    service.list_models = AsyncMock()
    service.select_model = AsyncMock()
    service.send_message = AsyncMock()
    service.is_generating = AsyncMock()
    service.get_last_response = AsyncMock()
    service.wait_and_get = AsyncMock()
    
    return service


@pytest.fixture
async def mcp_client(mock_service):
    """Create an MCP client for testing."""
    # We'll use the actual mcp server but with a mock lifespan
    # For simplicity, we'll just test the tool functions directly
    pass


@pytest.mark.asyncio
async def test_aizex_health_tool(mock_service):
    """Test the aizex_health tool."""
    from src.mcp_server.server import aizex_health, get_service_from_context
    
    # Mock the service retrieval
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        # health.snapshot should be a dict (from snapshot.to_dict())
        mock_service.health.return_value = MagicMock(
            ok=True,
            state="READY",
            error=None,
            page_url="https://chat.aizex.com",
            uptime_sec=100.5,
            snapshot={
                "last_response_text": "Hello",
                "current_model": "gpt-4",
                "available_models": ["gpt-4", "gpt-3.5"],
                "last_error": None,
            }
        )
        mock_service.state.status = AizexStatus.READY
        # Set last_error on the snapshot mock
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_health()
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.error is None
        assert result.page_url == "https://chat.aizex.com"
        assert result.uptime_sec == 100.5
        assert result.snapshot is not None
        # Check snapshot content
        assert result.snapshot["last_response_text"] == "Hello"
        assert result.snapshot["current_model"] == "gpt-4"
        assert result.snapshot["available_models"] == ["gpt-4", "gpt-3.5"]
        assert result.snapshot["last_error"] is None


@pytest.mark.asyncio
async def test_aizex_new_chat_tool(mock_service):
    """Test the aizex_new_chat tool."""
    from src.mcp_server.server import aizex_new_chat, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.new_chat.return_value = MagicMock(
            success=True,
            message="New chat created successfully",
            details={"action": "new_chat"}
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_new_chat()
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.message == "New chat created successfully"
        assert result.details == {"action": "new_chat"}


@pytest.mark.asyncio
async def test_aizex_list_models_tool(mock_service):
    """Test the aizex_list_models tool."""
    from src.mcp_server.server import aizex_list_models, get_service_from_context
    from src.browser.actions import ModelInfo as ActionsModelInfo
    from src.mcp_server.schemas import ModelInfo as SchemasModelInfo

    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response - create ModelInfo objects from actions module
        mock_models = [
            ActionsModelInfo(name="gpt-4", display_name="GPT-4", is_current=True),
            ActionsModelInfo(name="gpt-3.5", display_name="GPT-3.5", is_current=False),
        ]

        # Create a proper ModelListResult mock
        mock_result = MagicMock()
        mock_result.success = True
        mock_result.models = mock_models  # Use ModelInfo objects from actions module
        mock_result.current_model = "gpt-4"
        mock_result.message = "Found 2 models"

        mock_service.list_models.return_value = mock_result
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None

        # Call the tool
        result = await aizex_list_models()

        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert len(result.models) == 2
        # Check that models are ModelInfo objects from schemas module
        assert isinstance(result.models[0], SchemasModelInfo)
        assert result.models[0].name == "gpt-4"
        assert result.models[0].display_name == "GPT-4"
        assert result.models[0].is_current is True
        assert isinstance(result.models[1], SchemasModelInfo)
        assert result.models[1].name == "gpt-3.5"
        assert result.models[1].display_name == "GPT-3.5"
        assert result.models[1].is_current is False
        assert result.current_model == "gpt-4"
        assert result.message == "Found 2 models"


@pytest.mark.asyncio
async def test_aizex_select_model_tool(mock_service):
    """Test the aizex_select_model tool."""
    from src.mcp_server.server import aizex_select_model, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.select_model.return_value = MagicMock(
            success=True,
            message="Model 'gpt-4' selected successfully",
            details={"model_name": "gpt-4"}
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_select_model(model_name="gpt-4")
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.message == "Model 'gpt-4' selected successfully"
        assert result.details == {"model_name": "gpt-4"}


@pytest.mark.asyncio
async def test_aizex_send_message_tool(mock_service):
    """Test the aizex_send_message tool."""
    from src.mcp_server.server import aizex_send_message, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.send_message.return_value = MagicMock(
            success=True,
            message="Message sent successfully",
            details={"text_length": 5}
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_send_message(text="Hello")
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.message == "Message sent successfully"
        assert result.details == {"text_length": 5}


@pytest.mark.asyncio
async def test_aizex_is_generating_tool(mock_service):
    """Test the aizex_is_generating tool."""
    from src.mcp_server.server import aizex_is_generating, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.is_generating.return_value = MagicMock(
            is_generating=True,
            signal_type="stop_button",
            partial_text="Generating response...",
            message="Generation in progress (detected by stop_button)"
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_is_generating(use_text_fallback=False)
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.is_generating is True
        assert result.signal_type == "stop_button"
        assert result.partial_text == "Generating response..."
        assert "stop_button" in result.message


@pytest.mark.asyncio
async def test_aizex_get_last_response_tool(mock_service):
    """Test the aizex_get_last_response tool."""
    from src.mcp_server.server import aizex_get_last_response, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.get_last_response.return_value = MagicMock(
            success=True,
            text="This is the assistant's response",
            is_partial=False,
            message="Last response retrieved successfully"
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_get_last_response()
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.text == "This is the assistant's response"
        assert result.is_partial is False
        assert result.message == "Last response retrieved successfully"


@pytest.mark.asyncio
async def test_aizex_wait_and_get_tool(mock_service):
    """Test the aizex_wait_and_get tool."""
    from src.mcp_server.server import aizex_wait_and_get, get_service_from_context
    
    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock response
        mock_service.wait_and_get.return_value = MagicMock(
            success=True,
            text="Final response after waiting",
            is_partial=False,
            message="Response retrieved after wait"
        )
        mock_service.state.status = AizexStatus.READY
        mock_service.state.snapshot.last_error = None
        
        # Call the tool
        result = await aizex_wait_and_get(timeout_sec=10)
        
        # Verify result
        assert result.ok is True
        assert result.state == "READY"
        assert result.text == "Final response after waiting"
        assert result.is_partial is False
        assert result.message == "Response retrieved after wait"
        assert result.wait_time_sec is not None
        assert result.timeout_reached is False


@pytest.mark.asyncio
async def test_tool_error_handling(mock_service):
    """Test that tools properly handle errors."""
    from src.mcp_server.server import aizex_health, get_service_from_context

    with patch('src.mcp_server.server.get_service_from_context', return_value=mock_service):
        # Setup mock to return error result instead of raising exception
        # The tool has try-except, but let's test the normal error flow
        mock_service.health.return_value = MagicMock(
            ok=False,
            state="ERROR",
            error="Service unavailable",
            page_url=None,
            uptime_sec=None,
            snapshot=None
        )
        mock_service.state.status = AizexStatus.ERROR
        mock_service.state.snapshot.last_error = "Service unavailable"

        # Call the tool
        result = await aizex_health()

        # Verify error handling
        assert result.ok is False
        assert result.state == "ERROR"
        assert result.error == "Service unavailable"


def test_app_exists():
    """Test that the Starlette app exists."""
    from src.mcp_server.server import app
    assert app is not None
    assert hasattr(app, 'routes')


def test_mcp_exists():
    """Test that the FastMCP server exists."""
    from src.mcp_server.server import mcp
    assert mcp is not None
    assert hasattr(mcp, 'name')
    assert mcp.name == "aizex-mcp"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])