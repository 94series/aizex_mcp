"""Selector manager for Aizex MCP."""

import asyncio
import logging
from pathlib import Path
from typing import Any, Optional, Union

import yaml
from playwright.async_api import Locator, Page

from src.core.errors import SelectorNotFoundError

logger = logging.getLogger(__name__)


class SelectorManager:
    """Manages CSS selectors with primary/fallback strategy."""

    def __init__(self, selector_file: Path) -> None:
        """Initialize selector manager with YAML file."""
        self.selector_file = selector_file
        self._selectors: dict[str, dict[str, str]] = {}
        self._load_selectors()

    def _load_selectors(self) -> None:
        """Load selectors from YAML file."""
        try:
            with open(self.selector_file, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
                if not isinstance(data, dict):
                    raise ValueError(f"Invalid YAML structure in {self.selector_file}")
                self._selectors = data
                logger.info(f"Loaded {len(self._selectors)} selector keys from {self.selector_file}")
        except FileNotFoundError:
            logger.warning(f"Selector file not found: {self.selector_file}")
            self._selectors = {}
        except yaml.YAMLError as e:
            logger.error(f"Failed to parse YAML file {self.selector_file}: {e}")
            raise

    def get_spec(self, key: str) -> dict[str, str]:
        """Get selector specification for a key."""
        spec = self._selectors.get(key)
        if not spec:
            raise SelectorNotFoundError(key, f"Key '{key}' not found in selectors")
        return spec

    def format_selector(self, selector: str, **kwargs: Any) -> str:
        """Format a selector string with placeholders."""
        try:
            return selector.format(**kwargs)
        except KeyError as e:
            raise ValueError(f"Missing placeholder {e} in selector: {selector}") from e

    def locator(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> Locator:
        """Get a locator for the given selector key.
        
        Note: This method returns a Locator object without checking if it exists.
        Use exists() to check existence, or handle the potential absence in your code.
        """
        spec = self.get_spec(key)
        
        # Apply formatting if needed
        primary = spec.get("primary", "")
        fallback = spec.get("fallback", "")
        
        if fmt:
            primary = self.format_selector(primary, **fmt) if primary else ""
            fallback = self.format_selector(fallback, **fmt) if fallback else ""
        
        # Start with scope if provided
        if scope_key:
            scope_spec = self.get_spec(scope_key)
            scope_primary = scope_spec.get("primary", "")
            scope_fallback = scope_spec.get("fallback", "")
            
            # Try primary scope first
            if scope_primary:
                scope_locator = root.locator(scope_primary)
                # Try primary within scope
                if primary:
                    return scope_locator.locator(primary)
                # Try fallback within scope
                if fallback:
                    return scope_locator.locator(fallback)
            
            # Try fallback scope
            if scope_fallback:
                scope_locator = root.locator(scope_fallback)
                # Try primary within scope
                if primary:
                    return scope_locator.locator(primary)
                # Try fallback within scope
                if fallback:
                    return scope_locator.locator(fallback)
        
        # No scope or scope not specified, try direct selectors
        # Prefer primary over fallback
        if primary:
            return root.locator(primary)
        if fallback:
            return root.locator(fallback)
        
        # If we get here, neither selector is defined
        raise SelectorNotFoundError(
            key,
            f"No selector defined (primary: {primary}, fallback: {fallback})",
        )

    async def resolve(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> Locator:
        """Resolve a locator (alias for locator)."""
        return self.locator(root, key, scope_key=scope_key, **fmt)

    async def exists(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> bool:
        """Check if a selector exists."""
        spec = self.get_spec(key)
        primary = spec.get("primary", "")
        fallback = spec.get("fallback", "")
        
        if fmt:
            primary = self.format_selector(primary, **fmt) if primary else ""
            fallback = self.format_selector(fallback, **fmt) if fallback else ""
        
        # Helper function to check if a selector exists
        async def selector_exists(selector: str, scope: Optional[str] = None) -> bool:
            if not selector:
                return False
            try:
                if scope:
                    scope_locator = root.locator(scope)
                    locator = scope_locator.locator(selector)
                else:
                    locator = root.locator(selector)
                count = await locator.count()
                return count > 0
            except Exception:
                return False
        
        # Handle scope if provided
        if scope_key:
            scope_spec = self.get_spec(scope_key)
            scope_primary = scope_spec.get("primary", "")
            scope_fallback = scope_spec.get("fallback", "")
            
            # Try primary scope with primary selector
            if scope_primary and primary:
                if await selector_exists(primary, scope_primary):
                    return True
            
            # Try primary scope with fallback selector
            if scope_primary and fallback:
                if await selector_exists(fallback, scope_primary):
                    return True
            
            # Try fallback scope with primary selector
            if scope_fallback and primary:
                if await selector_exists(primary, scope_fallback):
                    return True
            
            # Try fallback scope with fallback selector
            if scope_fallback and fallback:
                if await selector_exists(fallback, scope_fallback):
                    return True
            
            # No scope selector found
            return False
        
        # No scope, try direct selectors
        # Try primary first
        if primary:
            if await selector_exists(primary):
                return True
        
        # Try fallback if primary not found or doesn't exist
        if fallback:
            if await selector_exists(fallback):
                return True
        
        # Neither selector exists
        return False

    async def click(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> None:
        """Click on a selector."""
        # First check if selector exists
        exists = await self.exists(root, key, scope_key=scope_key, **fmt)
        if not exists:
            raise SelectorNotFoundError(
                key,
                f"Selector not found (key: {key}, scope: {scope_key})",
            )
        
        # Get the locator and click
        locator = self.locator(root, key, scope_key=scope_key, **fmt)
        await locator.click()

    async def click_format(
        self,
        root: Union[Page, Locator],
        key: str,
        **fmt: Any,
    ) -> None:
        """Click on a formatted selector."""
        spec = self.get_spec(key)
        primary = spec.get("primary", "")
        fallback = spec.get("fallback", "")
        
        if not primary and not fallback:
            raise SelectorNotFoundError(key, "No selector defined")
        
        # Try primary first
        if primary:
            formatted = self.format_selector(primary, **fmt)
            try:
                locator = root.locator(formatted)
                if await locator.count() > 0:
                    await locator.click()
                    return
            except Exception:
                pass
        
        # Try fallback
        if fallback:
            formatted = self.format_selector(fallback, **fmt)
            try:
                locator = root.locator(formatted)
                if await locator.count() > 0:
                    await locator.click()
                    return
            except Exception:
                pass
        
        # If we get here, neither worked
        raise SelectorNotFoundError(
            key,
            f"No formatted selector found (primary: {primary}, fallback: {fallback})",
        )

    async def all_texts(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> list[str]:
        """Get all text contents matching the selector."""
        locator = self.locator(root, key, scope_key=scope_key, **fmt)
        count = await locator.count()
        
        texts = []
        for i in range(count):
            element = locator.nth(i)
            text = await element.text_content()
            if text:
                texts.append(text.strip())
        
        return texts

    async def text_list(
        self,
        root: Union[Page, Locator],
        key: str,
        *,
        scope_key: Optional[str] = None,
        **fmt: Any,
    ) -> list[str]:
        """Alias for all_texts."""
        return await self.all_texts(root, key, scope_key=scope_key, **fmt)

    async def wait_any(
        self,
        root: Union[Page, Locator],
        keys: list[str],
        timeout_ms: int = 10000,
    ) -> Optional[str]:
        """Wait for any of the given selectors to appear, return the first that does."""
        if not keys:
            return None
        
        start_time = asyncio.get_event_loop().time()
        timeout_sec = timeout_ms / 1000
        
        while asyncio.get_event_loop().time() - start_time < timeout_sec:
            for key in keys:
                try:
                    if await self.exists(root, key):
                        return key
                except Exception:
                    continue
            
            await asyncio.sleep(0.1)  # Small sleep to avoid busy waiting
        
        return None

    def reload(self) -> None:
        """Reload selectors from file."""
        self._load_selectors()

    def list_keys(self) -> list[str]:
        """List all available selector keys."""
        return list(self._selectors.keys())