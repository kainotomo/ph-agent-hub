# =============================================================================
# PH Agent Hub — Browser Tool Factory
# =============================================================================
# Playwright headless Chromium in sandbox container. Screenshot pages,
# extract rendered text, extract tables. IP-restricted (no internal
# network access).
#
# Security model:
#   1. URL validation — only HTTP/HTTPS, block private/internal IPs
#   2. Playwright in a separate sandbox (runs in-process for simplicity;
#      for production, should run in a separate container)
#   3. 30s timeout, viewport constraints
#   4. Screenshots stored in MinIO/S3
# =============================================================================

import base64
import io
import logging
import uuid
from typing import Any

from agent_framework import tool

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_TIMEOUT: int = 30_000  # milliseconds
DEFAULT_VIEWPORT_WIDTH: int = 1280
DEFAULT_VIEWPORT_HEIGHT: int = 720
DEFAULT_PRESIGNED_TTL: int = 3600  # 1 hour


def _get_bucket_prefix() -> str:
    """Return the MinIO bucket prefix from settings."""
    from ..core.config import settings
    return settings.MINIO_BUCKET_PREFIX

# Issue #783 — the URL rules live in ``_url_safety`` (one owner, shared with
# the interactive browser client and mirrored by the browser worker).
from ._url_safety import ALLOWED_SCHEMES, host_is_blocked, is_safe_url


# ---------------------------------------------------------------------------
# URL validation
# ---------------------------------------------------------------------------


def _is_safe_url(url: str) -> bool:
    """Reject URLs pointing to internal/private hosts (syntactic check)."""
    return is_safe_url(url)


# ---------------------------------------------------------------------------
# Audit target id
# ---------------------------------------------------------------------------

#: ``audit_logs.target_id`` is a CHAR(36) (see db/orm/audit_logs.py).  A
#: composed "{tenant_id}:{chat_session_id}" id is 73 characters for two UUIDs,
#: which MySQL rejects with DataError 1406 — and, because that insert used to
#: run on the chat turn's own session, the failed flush left the whole turn
#: needing a rollback.  The chat session id is the target; the tenant is
#: already a column of its own on the audit row.
AUDIT_TARGET_MAX_CHARS = 36


def audit_target_id(session_id: str) -> str:
    """Return the audit ``target_id`` for a chat session (fits CHAR(36))."""
    value = str(session_id or "").strip()
    if len(value) <= AUDIT_TARGET_MAX_CHARS:
        return value
    # A chat session id is a UUID (36 chars) so this branch is not reached in
    # practice; it keeps the insert valid instead of failing a tool call.
    return value[:AUDIT_TARGET_MAX_CHARS]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_bucket(tenant_id: str) -> str:
    """Return the MinIO bucket name for a tenant."""
    return f"{_get_bucket_prefix()}-{tenant_id}"


async def _upload_and_get_url(
    bucket: str,
    key: str,
    data: bytes,
    content_type: str,
    expires_in: int = DEFAULT_PRESIGNED_TTL,
) -> str:
    """Upload data to MinIO/S3 and return a presigned download URL."""
    from ..storage.s3 import generate_presigned_url, upload_object, ensure_bucket_exists
    await ensure_bucket_exists(bucket)
    await upload_object(bucket, key, data, content_type)
    return await generate_presigned_url(bucket, key, expires_in=expires_in)


# ---------------------------------------------------------------------------
# Tool factory
# ---------------------------------------------------------------------------


def build_browser_tools(
    tool_config: dict | None = None,
    tenant_id: str = "",
    *,
    db=None,
    session_id: str = "",
    user_id: str | None = None,
    is_temporary: bool = False,
) -> list:
    """Return a list of MAF @tool-decorated async functions for browser
    automation.

    Two modes, selected by ``config["mode"]``:

    * ``read_only`` (the default) — exactly the three original verbs
      (``take_screenshot``, ``extract_text``, ``extract_table``), unchanged.
    * ``interactive`` — those three *plus* the session-scoped interactive
      verbs (``browser_navigate``, ``browser_snapshot``, ``browser_click``,
      …) which drive the browser worker.

    Args:
        tool_config: Optional ``Tool.config`` JSON dict.  May include:
            - ``timeout`` (int): page load timeout in milliseconds (default 30000)
            - ``viewport_width`` (int): browser viewport width (default 1280)
            - ``viewport_height`` (int): browser viewport height (default 720)
            - ``mode`` (str): ``read_only`` (default) or ``interactive``
            - ``allowed_domains`` (list[str]): host suffixes the interactive
              verbs may navigate to; empty allows any public host
            - ``max_actions_per_run`` (int): interactive action budget per run
              (default 30)
            - ``session_ttl`` (int): idle seconds before the browser session
              expires (default 300)
            - ``snapshot_max_chars`` (int): cap on one snapshot's text
        tenant_id: The tenant ID for MinIO bucket resolution.
        db: The runner's async session.  Accepted for signature compatibility
            and intentionally unused: interactive audit rows go through their
            own short-lived session so a failed insert can never break the
            chat turn's transaction (see docs/browser-tool.md).
        session_id: The chat session; keys the browser session.
        user_id: The acting user (audit actor).
        is_temporary: Temporary sessions cannot use the interactive verbs.

    Returns:
        A list of callables ready to pass to ``Agent(tools=...)``.
    """
    config = tool_config or {}
    timeout_ms: int = int(config.get("timeout", DEFAULT_TIMEOUT))
    viewport_width: int = int(config.get("viewport_width", DEFAULT_VIEWPORT_WIDTH))
    viewport_height: int = int(config.get("viewport_height", DEFAULT_VIEWPORT_HEIGHT))
    max_content_length: int = int(config.get("max_length", 100_000))

    async def _get_browser_page(url: str):
        """Get a Playwright browser page, navigated to the given URL.

        Returns (page, browser) tuple or (None, error_dict).
        The caller is responsible for closing the browser.
        """
        if not _is_safe_url(url):
            logger.warning("Browser tool rejected unsafe URL: %s", url)
            return None, None, {
                "url": url,
                "error": "URL is not allowed (internal/private hosts are blocked)",
            }

        try:
            from playwright.async_api import async_playwright
        except ImportError:
            return None, None, {
                "url": url,
                "error": (
                    "Browser automation is not available. The playwright library "
                    "is not installed. Please contact your administrator."
                ),
            }

        pw = await async_playwright().start()
        try:
            browser = await pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-software-rasterizer",
                ],
            )
        except Exception as exc:
            await pw.stop()
            return None, None, {
                "url": url,
                "error": f"Failed to launch browser: {str(exc)}",
            }

        try:
            context = await browser.new_context(
                viewport={"width": viewport_width, "height": viewport_height},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                ),
            )
            page = await context.new_page()

            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            # Wait a bit for JS rendering
            await page.wait_for_timeout(2000)

            return page, browser, None
        except Exception as exc:
            await browser.close()
            await pw.stop()
            return None, None, {
                "url": url,
                "error": f"Failed to load page: {str(exc)}",
            }

    # ------------------------------------------------------------------
    @tool
    async def take_screenshot(url: str, selector: str | None = None) -> dict:
        """Take a screenshot of a web page or a specific element.

        Opens the URL in a headless browser, waits for the page to load,
        and captures a screenshot. The screenshot is stored and a download
        URL is returned.

        Args:
            url: The full URL to screenshot (must start with http:// or https://).
            selector: Optional CSS selector to screenshot only a specific element.

        Returns:
            A dict with:
            - ``url``: presigned download URL for the screenshot (PNG)
            - ``page_url``: the URL that was screenshot
            - ``size_bytes``: size of the screenshot
            - ``error``: error message if screenshot failed
        """
        if not url or not url.strip():
            return {"error": "No URL provided"}

        page, browser, error = await _get_browser_page(url)
        if error:
            return error

        try:
            if selector:
                element = await page.query_selector(selector)
                if not element:
                    await browser.close()
                    return {
                        "page_url": url,
                        "error": f"Element not found with selector: {selector}",
                    }
                screenshot_bytes = await element.screenshot(type="png")
            else:
                screenshot_bytes = await page.screenshot(type="png", full_page=True)

            await browser.close()
        except Exception as exc:
            await browser.close()
            logger.error("Screenshot failed for %s: %s", url, exc)
            return {"page_url": url, "error": f"Screenshot failed: {str(exc)}"}

        # Upload to MinIO/S3
        if not tenant_id:
            return {"page_url": url, "error": "Tenant ID not available for file storage"}

        try:
            bucket = _get_bucket(tenant_id)
            file_id = str(uuid.uuid4())
            key = f"generated/screenshots/{file_id}.png"
            download_url = await _upload_and_get_url(
                bucket, key, screenshot_bytes, "image/png"
            )

            logger.info("Screenshot saved: %s (%d bytes)", key, len(screenshot_bytes))
            return {
                "url": download_url,
                "page_url": url,
                "size_bytes": len(screenshot_bytes),
            }
        except Exception as exc:
            logger.error("Failed to upload screenshot: %s", exc)
            return {"page_url": url, "error": f"Failed to store screenshot: {str(exc)}"}

    # ------------------------------------------------------------------
    @tool
    async def extract_text(url: str) -> dict:
        """Extract rendered text content from a web page after JavaScript execution.

        Unlike fetch_url which only gets server-rendered HTML, this tool
        runs the page in a headless browser so JavaScript-rendered content
        is included.

        Args:
            url: The full URL to extract text from (must start with http:// or https://).

        Returns:
            A dict with:
            - ``url``: the URL that was fetched
            - ``title``: page title
            - ``text``: rendered text content of the page (truncated if too long)
            - ``text_length``: total character count before truncation
            - ``truncated``: True if text was truncated
            - ``error``: error message if extraction failed
        """
        if not url or not url.strip():
            return {"error": "No URL provided"}

        page, browser, error = await _get_browser_page(url)
        if error:
            return error

        try:
            title = await page.title()

            # Extract text from body
            text = await page.evaluate("""
                () => {
                    // Remove script, style, nav, footer elements
                    const elementsToRemove = document.querySelectorAll(
                        'script, style, nav, footer, header, noscript, iframe, svg'
                    );
                    elementsToRemove.forEach(el => el.remove());
                    return document.body ? document.body.innerText : '';
                }
            """)

            await browser.close()
        except Exception as exc:
            await browser.close()
            logger.error("Text extraction failed for %s: %s", url, exc)
            return {"url": url, "error": f"Text extraction failed: {str(exc)}"}

        # Clean up text
        text = text.strip()
        # Remove excessive blank lines
        import re
        text = re.sub(r'\n{3,}', '\n\n', text)

        text_length = len(text)
        truncated = text_length > max_content_length

        if truncated:
            text = text[:max_content_length] + f"\n\n... (truncated {text_length - max_content_length} more characters)"

        return {
            "url": url,
            "title": title,
            "text": text,
            "text_length": text_length,
            "truncated": truncated,
        }

    # ------------------------------------------------------------------
    @tool
    async def extract_table(url: str, table_index: int = 0) -> dict:
        """Extract HTML tables from a web page as structured data.

        Opens the URL in a headless browser, waits for JavaScript to
        render, then extracts tables. Returns the table at the given
        index as a list of dicts.

        Args:
            url: The full URL to extract tables from (must start with http:// or https://).
            table_index: Which table to extract (0 = first table, 1 = second, etc.).

        Returns:
            A dict with:
            - ``url``: the URL that was fetched
            - ``page_title``: page title
            - ``table_index``: which table was extracted
            - ``total_tables``: total number of tables found on the page
            - ``headers``: list of column headers
            - ``rows``: list of row dicts
            - ``error``: error message if extraction failed
        """
        if not url or not url.strip():
            return {"error": "No URL provided"}

        page, browser, error = await _get_browser_page(url)
        if error:
            return error

        try:
            page_title = await page.title()

            # Extract all tables as structured data
            tables_data = await page.evaluate("""
                () => {
                    const tables = document.querySelectorAll('table');
                    const result = [];
                    tables.forEach(table => {
                        const headers = [];
                        const rows = [];

                        // Get headers from thead or first row
                        const thead = table.querySelector('thead');
                        const headerRow = thead
                            ? thead.querySelector('tr')
                            : table.querySelector('tr');

                        if (headerRow) {
                            const cells = headerRow.querySelectorAll('th, td');
                            cells.forEach(cell => {
                                headers.push(cell.innerText.trim());
                            });
                        }

                        // Get data rows
                        const tbody = table.querySelector('tbody') || table;
                        const dataRows = tbody.querySelectorAll('tr');
                        dataRows.forEach((row, idx) => {
                            // Skip header row if we already got headers from thead
                            if (idx === 0 && headers.length > 0 && !table.querySelector('thead')) {
                                return;
                            }
                            const cells = row.querySelectorAll('td, th');
                            const rowData = [];
                            cells.forEach(cell => {
                                rowData.push(cell.innerText.trim());
                            });
                            if (rowData.length > 0) {
                                rows.push(rowData);
                            }
                        });

                        result.push({ headers, rows });
                    });
                    return result;
                }
            """)

            await browser.close()
        except Exception as exc:
            await browser.close()
            logger.error("Table extraction failed for %s: %s", url, exc)
            return {"url": url, "error": f"Table extraction failed: {str(exc)}"}

        total_tables = len(tables_data)

        if total_tables == 0:
            return {
                "url": url,
                "page_title": page_title,
                "table_index": table_index,
                "total_tables": 0,
                "headers": [],
                "rows": [],
                "error": "No tables found on this page",
            }

        if table_index >= total_tables:
            return {
                "url": url,
                "page_title": page_title,
                "table_index": table_index,
                "total_tables": total_tables,
                "headers": [],
                "rows": [],
                "error": f"Table index {table_index} out of range. There are {total_tables} tables on this page (indices 0-{total_tables - 1}).",
            }

        table = tables_data[table_index]
        headers = table.get("headers", [])
        raw_rows = table.get("rows", [])

        # Convert to list of dicts
        rows = []
        for raw_row in raw_rows:
            if headers:
                row_dict = {}
                for i, header in enumerate(headers):
                    val = raw_row[i] if i < len(raw_row) else ""
                    row_dict[header] = val
                rows.append(row_dict)
            else:
                # No headers — use column indices
                rows.append({str(i): val for i, val in enumerate(raw_row)})

        return {
            "url": url,
            "page_title": page_title,
            "table_index": table_index,
            "total_tables": total_tables,
            "headers": headers,
            "rows": rows,
        }

    base_tools = [take_screenshot, extract_text, extract_table]

    # ------------------------------------------------------------------
    # Interactive mode (Issue #783) — read_only returns the three verbs above
    # ------------------------------------------------------------------
    mode = str(config.get("mode") or "read_only").strip().lower()
    if mode != "interactive":
        return base_tools

    from ..core.config import settings
    from ._browser_worker import BrowserWorkerError, call_browser

    allowed_domains: list[str] = [
        str(d).strip().lower().lstrip(".").rstrip(".")
        for d in (config.get("allowed_domains") or [])
        if str(d).strip()
    ]
    max_actions: int = int(
        config.get("max_actions_per_run", settings.BROWSER_MAX_ACTIONS_PER_RUN)
    )
    session_ttl: int = int(
        config.get("session_ttl", settings.BROWSER_SESSION_TTL_SECONDS)
    )
    max_sessions: int = int(settings.BROWSER_MAX_SESSIONS_PER_TENANT)
    snapshot_max: int = int(
        config.get("snapshot_max_chars", settings.BROWSER_SNAPSHOT_MAX_CHARS)
    )

    def _gate():
        """Return ``(context, refusal)`` for an interactive verb.

        The refusal is a ready-to-return tool result.  An interactive browser
        is only available to a live, interactive chat run: not a temporary
        session, not a delegated child, not an unattended (autopilot /
        scheduled / widget) run, and never in a read-only or plan run.
        """
        if not tenant_id or not session_id:
            return None, {
                "error": "interactive_unavailable",
                "message": (
                    "the interactive browser needs a chat session; start a "
                    "normal chat and try again."
                ),
            }

        from ..agents import workspace_gate

        ctx = workspace_gate.current_context()
        if ctx is None or not ctx.run_id:
            return None, {
                "error": "interactive_unavailable",
                "message": (
                    "the interactive browser is only available during a live "
                    "chat turn (not in an unattended, scheduled or embedded "
                    "run). The read-only browser tools still work."
                ),
            }
        if is_temporary or ctx.is_temporary:
            return None, {
                "error": "interactive_unavailable",
                "message": (
                    "temporary (unsaved) chats cannot drive the interactive "
                    "browser; use a saved chat session."
                ),
            }
        if not ctx.pauses_allowed:
            return None, {
                "error": "interactive_unavailable",
                "message": (
                    "a delegated sub-agent cannot drive the interactive "
                    "browser; do it in the parent turn instead."
                ),
            }
        if ctx.access == workspace_gate.SESSION_ACCESS_READ_ONLY:
            return None, {
                "error": "interactive_unavailable",
                "message": (
                    "this run is read-only (plan mode or a read-only session), "
                    "so the interactive browser is disabled."
                ),
            }
        return ctx, None

    def _domain_allowed(url: str) -> bool:
        """True when *url*'s host is permitted by ``allowed_domains``."""
        if not allowed_domains:
            return True
        from urllib.parse import urlparse

        host = (urlparse(url or "").hostname or "").lower().rstrip(".")
        for suffix in allowed_domains:
            if host == suffix or host.endswith("." + suffix):
                return True
        return False

    async def _audit(ctx, action: str, details: dict) -> None:
        """Write one audit row for a mutating interactive verb (best effort).

        The row is written on its own short-lived session, like the workspace
        audit writer: a failed insert must not leave the chat turn's session
        needing a rollback (which is exactly how the CHAR(36) overflow in
        ``target_id`` used to break the turn).  The runner's ``db`` is
        deliberately not used here.
        """
        try:
            from ..db.base import AsyncSessionLocal
            from ..services.audit_service import (
                resolve_audit_actor,
                write_audit_log,
            )

            actor_user_id = user_id or getattr(ctx, "user_id", None)
            payload = {
                "tenant_id": tenant_id,
                "session_id": session_id,
                **(details or {}),
            }
            async with AsyncSessionLocal() as audit_db:
                actor = await resolve_audit_actor(audit_db, actor_user_id)
                if actor is None:
                    return
                await write_audit_log(
                    audit_db,
                    actor=actor,
                    action=f"browser.{action}",
                    target_type="browser_session",
                    target_id=audit_target_id(session_id),
                    payload=payload,
                    tenant_id=tenant_id,
                )
        except Exception:
            logger.debug("browser audit write failed", exc_info=True)

    async def _run(
        ctx,
        verb: str,
        *,
        payload: dict | None = None,
        create: bool = False,
        audit: tuple[str, dict] | None = None,
    ) -> dict:
        """Call the worker for one verb and translate failures to results."""
        try:
            result = await call_browser(
                verb,
                tenant_id=tenant_id,
                session_id=session_id,
                run_id=str(ctx.run_id or ""),
                payload=payload,
                session_ttl=session_ttl,
                max_sessions=max_sessions,
                max_actions=max_actions,
                create_if_missing=create,
                timeout=timeout_ms / 1000.0 + 15.0,
            )
        except BrowserWorkerError as exc:
            return exc.as_result()
        if audit is not None:
            await _audit(ctx, audit[0], audit[1])
        return result

    def _cap_snapshot(result: dict) -> dict:
        """Apply the per-tool snapshot character cap to a worker answer."""
        key = "text" if isinstance(result.get("text"), str) else "snapshot"
        text = result.get(key)
        if not isinstance(text, str) or len(text) <= snapshot_max:
            return result
        result = dict(result)
        result[key] = text[:snapshot_max]
        result["truncated"] = True
        return result

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    @tool
    async def browser_navigate(url: str) -> dict:
        """Open a URL in this chat's interactive browser session.

        Starts the session if it does not exist yet.  Page content is rendered
        with JavaScript, so this reaches pages the plain fetch_url tool cannot.
        Internal, private and link-local destinations are always refused.

        Args:
            url: The full URL to open (http:// or https://).

        Returns:
            A dict with ``page_url``, ``title`` and, when subresources were
            blocked by the egress guard, ``blocked_requests``.  A dict with
            ``error`` and ``message`` when the action was refused.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        if not _domain_allowed(url):
            return {
                "error": "domain_not_allowed",
                "message": (
                    f"{url} is not in this tool's allowed domains "
                    f"({', '.join(allowed_domains)})."
                ),
            }
        return await _run(
            ctx,
            "navigate",
            payload={"url": url, "timeout_ms": timeout_ms},
            create=True,
            audit=("navigate", {"url": url}),
        )

    @tool
    async def browser_snapshot() -> dict:
        """List the interactive elements of the current page with element refs.

        Call this after every navigation or action that changes the page, then
        pass the returned refs (``e1``, ``e2``, …) to browser_click,
        browser_type or browser_select.  Refs are only valid until the page
        changes.  The list is capped (about 80 elements / a few thousand
        characters) — if the page is unchanged the answer carries
        ``unchanged: true`` and costs very little.

        Returns:
            A dict with ``page_url``, ``title``, ``text`` (one line per
            element: ``[e1] a text="Sign in" href=/login``), ``elements``
            (count), ``truncated`` and, when nothing changed, ``unchanged``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        result = await _run(ctx, "snapshot")
        if "error" in result:
            return result
        return _cap_snapshot(result)

    @tool
    async def browser_click(ref: str) -> dict:
        """Click an element of the current page by its snapshot ref.

        Args:
            ref: The element ref from the last browser_snapshot (e.g. ``e4``).

        Returns:
            A dict with the new ``page_url`` and ``title``; ``page_changed``
            is true when the click navigated, in which case call
            browser_snapshot again before the next action.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx,
            "click",
            payload={"ref": ref, "timeout_ms": timeout_ms},
            audit=("click", {"ref": ref}),
        )

    @tool
    async def browser_type(ref: str, text: str, submit: bool = False) -> dict:
        """Type text into a field of the current page, replacing its content.

        Args:
            ref: The element ref of the input / textarea.
            text: The text to enter.
            submit: Press Enter after typing (default False).

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx,
            "type",
            payload={"ref": ref, "text": text, "submit": bool(submit)},
            audit=("type", {"ref": ref, "chars": len(text or "")}),
        )

    @tool
    async def browser_select(ref: str, value: str) -> dict:
        """Choose an option in a <select> element of the current page.

        Args:
            ref: The element ref of the select element.
            value: The option value (or its label) to select.

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx,
            "select",
            payload={"ref": ref, "value": value},
            audit=("select", {"ref": ref}),
        )

    @tool
    async def browser_press(key: str) -> dict:
        """Press a keyboard key on the current page (e.g. ``Enter``, ``Escape``).

        Args:
            key: A Playwright key name such as ``Enter``, ``Tab`` or ``Escape``.

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx, "press", payload={"key": key}, audit=("press", {"key": key})
        )

    @tool
    async def browser_scroll(direction: str = "down", amount: int = 800) -> dict:
        """Scroll the current page.

        Args:
            direction: ``down``, ``up``, ``top`` or ``bottom``.
            amount: Pixels to scroll for up/down (default 800).

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx,
            "scroll",
            payload={"direction": direction, "amount": int(amount)},
        )

    @tool
    async def browser_wait_for(
        selector: str | None = None, ms: int | None = None
    ) -> dict:
        """Wait for a CSS selector to appear, or simply wait a number of ms.

        Args:
            selector: CSS selector to wait for (optional).
            ms: Milliseconds to wait when no selector is given (optional).

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(
            ctx,
            "wait_for",
            payload={"selector": selector, "ms": ms, "timeout_ms": timeout_ms},
        )

    @tool
    async def browser_back() -> dict:
        """Go back to the previous page in this browser session.

        Returns:
            A dict with the new ``page_url`` and ``title``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(ctx, "back")

    # ------------------------------------------------------------------
    # Capture, tabs, cleanup
    # ------------------------------------------------------------------

    @tool
    async def browser_screenshot(full_page: bool = True) -> dict:
        """Screenshot the current page of the interactive browser session.

        Args:
            full_page: Capture the whole scrollable page (default True).

        Returns:
            A dict with ``url`` (presigned download link for the PNG),
            ``page_url``, ``title`` and ``size_bytes``, or an ``error``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        result = await _run(ctx, "screenshot", payload={"full_page": bool(full_page)})
        if "error" in result:
            return result

        image_b64 = result.pop("image_base64", "")
        if not image_b64:
            return {"page_url": result.get("page_url", ""), "error": "Empty screenshot"}
        try:
            data = base64.b64decode(image_b64)
        except Exception:
            return {"page_url": result.get("page_url", ""), "error": "Invalid screenshot data"}

        try:
            bucket = _get_bucket(tenant_id)
            key = f"generated/screenshots/{uuid.uuid4()}.png"
            download_url = await _upload_and_get_url(
                bucket, key, data, "image/png"
            )
        except Exception as exc:
            logger.error("Failed to upload browser screenshot: %s", exc)
            return {
                "page_url": result.get("page_url", ""),
                "error": f"Failed to store screenshot: {exc}",
            }
        result["url"] = download_url
        result["size_bytes"] = len(data)
        return result

    @tool
    async def browser_tabs_list() -> dict:
        """List the open tabs of this browser session.

        Returns:
            A dict with ``tabs`` (index, url, title, active) and ``active``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(ctx, "tabs")

    @tool
    async def browser_tab_select(index: int) -> dict:
        """Switch to another tab of this browser session.

        Args:
            index: The tab index from browser_tabs_list.

        Returns:
            A dict with the newly active ``page_url`` and ``title``.
        """
        ctx, refusal = _gate()
        if refusal:
            return refusal
        return await _run(ctx, "tab_select", payload={"index": int(index)})

    @tool
    async def browser_close() -> dict:
        """Close this chat's interactive browser session and free its memory.

        Always safe to call — closing a session that does not exist succeeds.
        A later browser_navigate starts a fresh session.

        Returns:
            A dict with ``closed`` (bool) and ``session_id``.
        """
        if not tenant_id or not session_id:
            return {"error": "interactive_unavailable", "message": "no chat session"}
        try:
            return await call_browser(
                "close", tenant_id=tenant_id, session_id=session_id
            )
        except BrowserWorkerError as exc:
            return exc.as_result()

    return base_tools + [
        browser_navigate,
        browser_snapshot,
        browser_click,
        browser_type,
        browser_select,
        browser_press,
        browser_scroll,
        browser_wait_for,
        browser_back,
        browser_screenshot,
        browser_tabs_list,
        browser_tab_select,
        browser_close,
    ]
