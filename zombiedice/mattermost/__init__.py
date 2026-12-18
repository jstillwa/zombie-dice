"""Mattermost frontend: self-serve registration, slash command, actions."""

# Re-exported for the blueprint and renderers; the canonical definition lives
# in zombiedice.assets alongside the other public-URL helpers.
from ..assets import public_base_url

__all__ = ["public_base_url"]
