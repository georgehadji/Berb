"""Addresses of the scholarly APIs, and how Berb introduces itself to them."""

from __future__ import annotations

from berb import __version__

ARXIV_API = "https://export.arxiv.org/api/query"
CROSSREF_WORKS = "https://api.crossref.org/works"
OPENALEX_WORKS = "https://api.openalex.org/works"
S2_GRAPH = "https://api.semanticscholar.org/graph/v1"

# OpenAlex and Crossref answer faster when a caller leaves a contact address.
CONTACT_EMAIL = "berb@users.noreply.github.com"


def user_agent(email: str = CONTACT_EMAIL) -> str:
    """The User-Agent header for a scholarly API."""
    return f"Berb/{__version__} (mailto:{email})"
