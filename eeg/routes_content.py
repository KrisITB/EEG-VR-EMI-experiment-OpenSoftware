"""CMS content API route registration."""

from __future__ import annotations

import os
from pathlib import Path

from eeg.content import ContentService


def register_content_routes(app, state) -> None:
    """
    Register API routes for serving CMS content.

    Parameters
    ----------
    app : FastAPI
        The FastAPI application instance.
    state : AppState
        The global application state.
    """
    def content_service() -> ContentService:
        """
        Instantiate and configure the ContentService.

        Returns
        -------
        ContentService
            The configured service for reading CMS bundles.
        """
        # Resolve the content directory, falling back to a _cms directory inside the base data dir
        content_dir = Path(os.getenv("EEG_CMS_DIR", str(state.protocols.base_dir / "_cms")))
        return ContentService(content_dir=content_dir)

    @app.get("/api/content/ui")
    async def ui_content():
        """
        Serve the UI content bundle.

        Returns
        -------
        dict
            The compiled UI content bundle.
        """
        # Fetch and return the UI-specific content
        return content_service().ui_bundle()

    @app.get("/api/content/help")
    async def help_content():
        """
        Serve the help content bundle.

        Returns
        -------
        dict
            The compiled help content bundle.
        """
        # Fetch and return the help-specific content
        return content_service().help_bundle()
