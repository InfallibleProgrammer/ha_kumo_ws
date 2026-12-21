"""Shared test setup."""

# Home Assistant makes `httpx` an alias of `httpx2` when it is imported, and refuses
# if httpx was imported first. Load it before any test module, as at runtime.
import homeassistant  # noqa: F401
