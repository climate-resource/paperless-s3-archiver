"""
The paperless-ngx REST API

Paperless is the index and the UI, not the archive of record. This client only
reads: what the documents and tags currently are, the original bytes of a
document, and when the break-glass account last logged in. Who may see a document is decided inside paperless,
never by these jobs.
"""

import os
from http import HTTPStatus
from typing import Any

import requests

#: Long enough for a slow page of documents, short enough that a wedged instance
#: fails the job rather than hanging a timer unit forever.
TIMEOUT_SECONDS = 60

#: Paperless caps page size; 250 keeps the number of round trips low without
#: asking for a page it will refuse.
PAGE_SIZE = 250


class MissingToken(Exception):
    """No paperless API token in the environment."""


class DocumentNotFound(Exception):
    """
    The API answered 404 for a document

    Deliberately not interpreted. A document deleted inside its withdrawal
    window and a document this account was never granted look identical from
    here, and only the first may be forgotten.
    """


class PaperlessAPI:
    """A thin authenticated wrapper over one instance's REST API."""

    def __init__(self, *, api_base: str, entity: str, token: str | None = None) -> None:
        token = token if token is not None else os.environ.get("PAPERLESS_ARCHIVE_API_TOKEN", "")
        if not token:
            raise MissingToken(f"No paperless API token in the environment for {entity}")
        self.base = api_base.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Token {token}", "Accept": "application/json"})

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """
        GET one resource

        Parameters
        ----------
        path
            The path below the API base, starting with a slash.
        **params
            Query parameters.

        Returns
        -------
        :
            The decoded response body.
        """
        resp = self.session.get(f"{self.base}{path}", params=params, timeout=TIMEOUT_SECONDS)
        resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        return body

    def document(self, doc_id: int) -> dict[str, Any]:
        """
        One document as it is now

        Parameters
        ----------
        doc_id
            The paperless document id.

        Returns
        -------
        :
            The document resource.

        Raises
        ------
        DocumentNotFound
            On a 404, so the caller can keep the job rather than treat a missing
            permission as a deletion.
        """
        try:
            return self.get(f"/documents/{doc_id}/")
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == HTTPStatus.NOT_FOUND:
                raise DocumentNotFound(f"document {doc_id} is not visible to this account") from exc
            raise

    def original(self, doc_id: int) -> bytes:
        """
        The original file as paperless received it

        Read through the API rather than off the media volume, because
        `PAPERLESS_FILENAME_FORMAT` moves the file whenever its title or
        correspondent changes, and a document waiting to be classified is
        exactly one whose title and correspondent are about to change.

        Parameters
        ----------
        doc_id
            The paperless document id.

        Returns
        -------
        :
            The bytes of the original, not the archive rendition.
        """
        resp = self.session.get(
            f"{self.base}/documents/{doc_id}/download/",
            params={"original": "true"},
            headers={"Accept": "*/*"},
            timeout=TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.content

    def all_pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        """
        Every result from a paginated collection

        Parameters
        ----------
        path
            The collection's path, starting with a slash.
        **params
            Query parameters, applied to every page.

        Returns
        -------
        :
            Every result, in the order the API returned them.
        """
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get(path, page=page, page_size=PAGE_SIZE, **params)
            out.extend(data.get("results", []))
            if not data.get("next"):
                return out
            page += 1
