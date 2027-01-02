"""arXiv API client powered by the ``arxiv`` library.

The ``arxiv`` pip package (2.4+) provides robust arXiv search with
built-in rate limiting, retries, pagination, and PDF download support.

Public API
----------
- ``search_arxiv(query, limit, sort_by, year_min)`` → ``list[Paper]``
- ``download_pdf(arxiv_id, dirpath)`` → ``Path | None``
- ``get_paper_by_id(arxiv_id)`` → ``Paper | None``

Circuit breaker is preserved for extra resilience beyond the library's
built-in retry logic.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

try:
    import arxiv  # pip install arxiv
except ImportError:
    arxiv = None  # type: ignore[assignment]

from berb.literature._circuit_breaker import RateLimitBreaker
from berb.literature.models import Author, Paper

logger = logging.getLogger(__name__)

_breaker = RateLimitBreaker("arXiv", initial_cooldown_sec=180)
# With more words than this, hardly any paper contains them all.
_MAX_WORDS = 4


# ---------------------------------------------------------------------------
# Shared arxiv.Client instance (reuses connection, respects rate limits)
# ---------------------------------------------------------------------------

_client: arxiv.Client | None = None


def _get_client() -> arxiv.Client:
    """Get or create the shared arxiv Client."""
    global _client  # noqa: PLW0603
    if _client is None:
        _client = arxiv.Client(
            page_size=100,  # fetch up to 100 per API call
            delay_seconds=3.1,  # arXiv requires ≥3s between requests
            num_retries=3,  # built-in retry on failure
        )
    return _client


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _all_words(query: str) -> str:
    """A short plain query in the form that needs every word; any other query unchanged.

    arXiv answers a plain query with papers that contain any of its words.
    """
    words = query.split()
    if not 1 < len(words) <= _MAX_WORDS or re.search(r'[:"()]|\b(AND|OR|ANDNOT)\b', query):
        return query
    return " AND ".join(f"all:{word}" for word in words)


def search_arxiv(
    query: str,
    *,
    limit: int = 50,
    sort_by: str = "relevance",
    year_min: int = 0,
    raise_on_failure: bool = False,
) -> list[Paper]:
    """Search arXiv for papers matching *query*.

    Parameters
    ----------
    query:
        Free-text search query. Supports arXiv field syntax
        (e.g., ``ti:transformer``, ``au:vaswani``, ``cat:cs.LG``).
    limit:
        Maximum number of results (up to 300).
    sort_by:
        Sort criterion: "relevance", "submitted_date", or "last_updated".
    year_min:
        If > 0, only return papers published in this year or later.
    raise_on_failure:
        Raise ``RuntimeError`` instead of returning ``[]`` when the library is
        missing, the circuit breaker is open or the request fails, so callers
        can tell an outage from a genuinely empty result.

    Returns
    -------
    list[Paper]
        Parsed papers. Empty list on failure unless ``raise_on_failure`` is set.
    """
    if arxiv is None:
        logger.warning("arxiv library not installed — skipping arXiv search")
        if raise_on_failure:
            raise RuntimeError("arxiv library not installed")
        return []
    if not _breaker.allows_request():
        logger.info("[rate-limit] arXiv circuit breaker OPEN — skipping")
        if raise_on_failure:
            raise RuntimeError("arXiv circuit breaker open")
        return []

    limit = min(limit, 300)

    sort_map = {
        "relevance": arxiv.SortCriterion.Relevance,
        "submitted_date": arxiv.SortCriterion.SubmittedDate,
        "last_updated": arxiv.SortCriterion.LastUpdatedDate,
    }
    criterion = sort_map.get(sort_by, arxiv.SortCriterion.Relevance)

    papers: list[Paper] = []
    try:
        client = _get_client()
        for text in dict.fromkeys((_all_words(query), query)):
            search = arxiv.Search(
                query=text,
                max_results=limit,
                sort_by=criterion,
                sort_order=arxiv.SortOrder.Descending,
            )
            results = [_convert_result(result) for result in client.results(search)]
            if results:
                papers = [p for p in results if not (year_min > 0 and p.year < year_min)]
                break
        _breaker.record_success()
        logger.info("arXiv: found %d papers for %r", len(papers), query)
    except arxiv.HTTPError as exc:
        logger.warning("arXiv HTTP error: %s", exc)
        _breaker.record_failure()
        if raise_on_failure:
            raise RuntimeError(f"arXiv HTTP error: {exc}") from exc
    except arxiv.UnexpectedEmptyPageError as exc:
        logger.warning("arXiv returned unexpected empty page for %r", query)
        _breaker.record_failure()
        if raise_on_failure:
            raise RuntimeError("arXiv returned an unexpected empty page") from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("arXiv search failed: %s", exc)
        _breaker.record_failure()
        if raise_on_failure:
            raise RuntimeError(f"arXiv search failed: {exc}") from exc

    return papers


def get_paper_by_id(arxiv_id: str) -> Paper | None:
    """Fetch a single paper by arXiv ID (e.g., '2301.00001')."""
    if arxiv is None:
        logger.warning("arxiv library not installed — cannot look up %s", arxiv_id)
        return None
    try:
        search = arxiv.Search(id_list=[arxiv_id])
        client = _get_client()
        for result in client.results(search):
            return _convert_result(result)
    except Exception as exc:  # noqa: BLE001
        logger.warning("arXiv ID lookup failed for %s: %s", arxiv_id, exc)
    return None


def download_pdf(
    arxiv_id: str,
    dirpath: str | Path = ".",
    filename: str = "",
) -> Path | None:
    """Download PDF for a given arXiv ID.

    Parameters
    ----------
    arxiv_id:
        arXiv paper ID (e.g., '2301.00001').
    dirpath:
        Directory to save the PDF.
    filename:
        Custom filename. If empty, uses ``{arxiv_id}.pdf``.

    Returns
    -------
    Path | None
        Path to downloaded PDF, or None on failure.
    """
    if arxiv is None:
        logger.warning("arxiv library not installed — cannot download PDF")
        return None
    try:
        search = arxiv.Search(id_list=[arxiv_id])
        client = _get_client()
        for result in client.results(search):
            dirpath = Path(dirpath)
            dirpath.mkdir(parents=True, exist_ok=True)
            fname = filename or f"{arxiv_id.replace('/', '_')}.pdf"
            result.download_pdf(dirpath=str(dirpath), filename=fname)
            pdf_path = dirpath / fname
            logger.info("Downloaded arXiv PDF: %s → %s", arxiv_id, pdf_path)
            return pdf_path
    except Exception as exc:  # noqa: BLE001
        logger.warning("PDF download failed for %s: %s", arxiv_id, exc)
    return None


def search_arxiv_advanced(
    *,
    title: str = "",
    author: str = "",
    abstract: str = "",
    category: str = "",
    limit: int = 50,
    year_min: int = 0,
) -> list[Paper]:
    """Advanced arXiv search using field-specific queries.

    Example: search_arxiv_advanced(title="transformer", category="cs.LG")
    """
    parts = []
    if title:
        parts.append(f"ti:{title}")
    if author:
        parts.append(f"au:{author}")
    if abstract:
        parts.append(f"abs:{abstract}")
    if category:
        parts.append(f"cat:{category}")

    if not parts:
        return []

    query = " AND ".join(parts)
    return search_arxiv(query, limit=limit, year_min=year_min)


# ---------------------------------------------------------------------------
# Internal: convert arxiv.Result → Paper
# ---------------------------------------------------------------------------


def _convert_result(result: arxiv.Result) -> Paper:
    """Convert an ``arxiv.Result`` to our ``Paper`` dataclass."""
    # Extract arXiv ID from entry_id URL
    arxiv_id = ""
    if result.entry_id:
        m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?$", result.entry_id)
        if m:
            arxiv_id = m.group(1)

    # Authors
    authors = tuple(Author(name=a.name) for a in result.authors)

    # Year from published date
    year = result.published.year if result.published else 0

    # DOI
    doi = result.doi or ""

    # Primary category as venue
    venue = result.primary_category or ""

    # Prefer HTML abstract URL
    url = f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else result.entry_id

    return Paper(
        paper_id=f"arxiv-{arxiv_id}" if arxiv_id else f"arxiv-{result.entry_id}",
        title=result.title or "",
        authors=authors,
        year=year,
        abstract=result.summary or "",
        venue=venue,
        citation_count=0,  # arXiv doesn't provide citation counts
        doi=doi,
        arxiv_id=arxiv_id,
        url=url,
        source="arxiv",
    )
