"""Chromium session registry and verbs for the browser worker (Issue #783).

One ``BrowserSession`` holds one Playwright ``BrowserContext`` (its own
cookies, storage and pages) plus the element-ref map produced by the last
snapshot.  Sessions are keyed by the hub-minted ``browser_session_id`` and
die on an idle TTL or an explicit ``close``.

Playwright is imported lazily inside :meth:`SessionManager._ensure_browser`
so this module imports (and its tests run) without a Chromium binary.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import time
import uuid
from typing import Any

from . import guard
from .refs import REF_CAP, snapshot_hash, snapshot_text

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_MS = 30_000
DEFAULT_VIEWPORT_WIDTH = 1280
DEFAULT_VIEWPORT_HEIGHT = 720
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-software-rasterizer",
]

_REF_RE = re.compile(r"^e\d+$")

#: Collects visible, enabled interactive nodes, stamps ``data-ph-ref="eN"``
#: on them in DOM order and returns a description per node.  Old stamps are
#: cleared first, so a ref always means the element it was stamped on.
SNAPSHOT_JS = """
(cap) => {
  document.querySelectorAll('[data-ph-ref]').forEach(
    (el) => el.removeAttribute('data-ph-ref')
  );
  const selector = [
    'a[href]', 'button', 'input', 'select', 'textarea',
    '[role=button]', '[role=link]', '[role=checkbox]', '[role=tab]',
    '[role=menuitem]', '[onclick]', '[tabindex]:not([tabindex="-1"])'
  ].join(',');
  const out = [];
  let n = 0;
  for (const el of document.querySelectorAll(selector)) {
    if (n >= cap) break;
    const tag = el.tagName.toLowerCase();
    if (tag === 'input' && (el.type || '').toLowerCase() === 'hidden') continue;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (rect.width <= 0 || rect.height <= 0) continue;
    if (style.visibility === 'hidden' || style.display === 'none') continue;
    if (el.disabled) continue;
    n += 1;
    const ref = 'e' + n;
    el.setAttribute('data-ph-ref', ref);
    const label = (el.getAttribute('aria-label') || el.getAttribute('placeholder')
      || el.getAttribute('title') || '').trim();
    const raw = (el.innerText || el.value || '').replace(/\\s+/g, ' ').trim();
    out.push({
      ref: ref,
      tag: tag,
      type: (el.getAttribute('type') || '').toLowerCase(),
      role: (el.getAttribute('role') || '').toLowerCase(),
      label: label.slice(0, 120),
      text: raw.slice(0, 120),
      value: (typeof el.value === 'string' ? el.value : '').slice(0, 120),
      href: (el.getAttribute('href') || '').slice(0, 300),
      disabled: false,
    });
  }
  return out;
}
"""


class WorkerError(Exception):
    """A structured failure: ``code`` is stable, ``message`` is for the model."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _is_timeout(exc: BaseException) -> bool:
    return "timeout" in type(exc).__name__.lower()


def _is_target_closed(exc: BaseException) -> bool:
    """True when Playwright reports that the browser/context/page is gone."""
    name = type(exc).__name__.lower()
    if "targetclosed" in name or "browserclosed" in name:
        return True
    return "has been closed" in str(exc).lower()


class BrowserSession:
    """One live Chromium context and the state the verbs need."""

    def __init__(self, session_id: str, context: Any, page: Any, ttl_seconds: int):
        self.id = session_id
        self.context = context
        self.page = page
        self.pages: list = [page]
        self.ttl_seconds = ttl_seconds
        self.refs: set[str] = set()
        self.snapshot_digest = ""
        self.blocked: list[str] = []
        self.dialogs: list[str] = []
        self.created_at = time.time()
        self.last_used = time.monotonic()

    def touch(self) -> None:
        self.last_used = time.monotonic()

    def expire_refs(self) -> None:
        self.refs = set()
        self.snapshot_digest = ""


class SessionManager:
    """Owns the browser process and the session map of one worker instance."""

    def __init__(
        self,
        *,
        ttl_seconds: int = 300,
        snapshot_max_chars: int = 8000,
        max_sessions: int = 8,
        reap_interval_seconds: float = 30.0,
        instance_id: str | None = None,
    ) -> None:
        self.ttl_seconds = int(ttl_seconds)
        self.snapshot_max_chars = int(snapshot_max_chars)
        self.max_sessions = int(max_sessions)
        self.reap_interval_seconds = float(reap_interval_seconds)
        self.instance_id = instance_id or uuid.uuid4().hex
        self._sessions: dict[str, BrowserSession] = {}
        self._playwright: Any = None
        self._browser: Any = None
        self._browser_lock = asyncio.Lock()
        self._reaper: asyncio.Task | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def browser_alive(self) -> bool:
        """True when the Chromium process this manager launched is still up."""
        browser = self._browser
        if browser is None:
            return False
        try:
            return bool(browser.is_connected())
        except Exception:
            return False

    async def discard_browser(self) -> None:
        """Forget a dead browser and every session that lived in it.

        A crashed Chromium takes all of its contexts with it, so the session
        map is cleared as well: the next verb answers ``session_not_found``
        (the hub maps that to ``session_lost``) instead of failing with a
        Playwright traceback.
        """
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        if self._sessions:
            self._sessions.clear()
            logger.info("dropped every browser session after a browser crash")
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                logger.debug("closing a dead browser failed", exc_info=True)
        if playwright is not None:
            try:
                await playwright.stop()
            except Exception:
                logger.debug("stopping a dead playwright failed", exc_info=True)

    async def _crash_error(self, exc: BaseException) -> WorkerError:
        """Drop a dead browser and build the structured error for it.

        Returned (not raised) so a verb can ``raise await self._crash_error``.
        """
        logger.warning("browser worker %s: chromium died (%s)", self.instance_id, exc)
        await self.discard_browser()
        return WorkerError(
            "browser_crashed",
            "the browser process died, so the page and its refs are gone; "
            "call browser_navigate to start a new session.",
            503,
        )

    async def ensure_browser(self) -> Any:
        """Launch Chromium on first use and reuse it while it stays alive."""
        async with self._browser_lock:
            if self._browser is not None and self.browser_alive():
                return self._browser
            if self._browser is not None:
                logger.warning(
                    "browser worker %s: chromium is gone, relaunching",
                    self.instance_id,
                )
                await self.discard_browser()
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
            self._browser = await self._playwright.chromium.launch(
                headless=True, args=LAUNCH_ARGS
            )
            logger.info("browser worker launched chromium (%s)", self.instance_id)
            return self._browser

    def start_reaper(self) -> None:
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reaper_loop())

    async def shutdown(self) -> None:
        if self._reaper is not None:
            self._reaper.cancel()
            try:
                await self._reaper
            except (asyncio.CancelledError, Exception):
                pass
            self._reaper = None
        await self.close_all()
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                logger.warning("closing chromium failed", exc_info=True)
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                logger.warning("stopping playwright failed", exc_info=True)
            self._playwright = None

    async def _reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(self.reap_interval_seconds)
            try:
                await self.reap_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("browser session reaper failed")

    async def reap_once(self) -> int:
        now = time.monotonic()
        expired = [
            sid
            for sid, sess in self._sessions.items()
            if now - sess.last_used > sess.ttl_seconds
        ]
        for sid in expired:
            await self.close(sid)
        if expired:
            logger.info("reaped %d idle browser session(s)", len(expired))
        return len(expired)

    async def close_all(self) -> None:
        for sid in list(self._sessions):
            await self.close(sid)

    # ------------------------------------------------------------------
    # Session map
    # ------------------------------------------------------------------

    async def create(self, tenant_id: str, chat_session_id: str) -> BrowserSession:
        await self.reap_once()
        if len(self._sessions) >= self.max_sessions:
            raise WorkerError(
                "too_many_sessions",
                f"the browser worker already holds {self.max_sessions} sessions; "
                "close one with browser_close and retry",
                429,
            )
        browser = await self.ensure_browser()
        try:
            context = await browser.new_context(
                viewport={
                    "width": DEFAULT_VIEWPORT_WIDTH,
                    "height": DEFAULT_VIEWPORT_HEIGHT,
                },
                user_agent=DEFAULT_USER_AGENT,
                accept_downloads=False,
                ignore_https_errors=False,
            )
        except Exception as exc:
            if _is_target_closed(exc):
                # Chromium died between the health check and new_context (a
                # missing font, an OOM kill, a crashed renderer).  Drop the
                # dead process so the next call relaunches, and report a
                # structured error instead of an unhandled 500.
                await self.discard_browser()
                raise WorkerError(
                    "browser_crashed",
                    "the browser process died while opening a page; nothing "
                    "was created — retry browser_navigate",
                    503,
                ) from exc
            raise
        sid = uuid.uuid4().hex
        page = await context.new_page()
        sess = BrowserSession(sid, context, page, self.ttl_seconds)
        await self._install_guards(sess)
        self._sessions[sid] = sess
        logger.info(
            "browser session %s created (tenant=%s chat=%s)",
            sid, tenant_id, chat_session_id,
        )
        return sess

    async def _install_guards(self, sess: BrowserSession) -> None:
        async def _route(route, request):
            ok, reason = await guard.origin_allowed(request.url)
            if not ok:
                if len(sess.blocked) < 50:
                    sess.blocked.append(request.url[:300])
                logger.warning("blocked browser request: %s (%s)", request.url, reason)
                await route.abort()
                return
            await route.continue_()

        await sess.context.route("**/*", _route)

        def _on_dialog(dialog):
            sess.dialogs.append(
                f"{getattr(dialog, 'type', 'dialog')}: {getattr(dialog, 'message', '')}"[:300]
            )
            asyncio.ensure_future(dialog.dismiss())

        def _on_page(page):
            if page not in sess.pages:
                sess.pages.append(page)
            page.on("dialog", _on_dialog)

        sess.page.on("dialog", _on_dialog)
        sess.context.on("page", _on_page)

    def get(self, session_id: str) -> BrowserSession:
        sess = self._sessions.get(session_id)
        if sess is not None and not self.browser_alive():
            # Chromium died under this session (crash, OOM kill).  Its
            # contexts are gone too, so report the same 404 the reaper would
            # give instead of a Playwright traceback on every later verb.
            self._sessions.clear()
            sess = None
        if sess is None:
            raise WorkerError(
                "session_not_found",
                "no such browser session in this worker (it expired or the "
                "worker restarted); start with browser_navigate again",
                404,
            )
        if time.monotonic() - sess.last_used > sess.ttl_seconds:
            raise WorkerError(
                "session_not_found",
                "the browser session expired after its idle timeout; start "
                "with browser_navigate again",
                404,
            )
        return sess

    def describe(self, session_id: str) -> dict:
        sess = self.get(session_id)
        sess.touch()
        return {
            "session_id": sess.id,
            "instance_id": self.instance_id,
            "page_url": str(getattr(sess.page, "url", "") or ""),
            "tabs": len(sess.pages),
            "created_at": sess.created_at,
        }

    async def close(self, session_id: str) -> dict:
        sess = self._sessions.pop(session_id, None)
        if sess is None:
            return {"closed": False, "session_id": session_id}
        try:
            await sess.context.close()
        except Exception:
            logger.warning("closing browser session %s failed", session_id, exc_info=True)
        return {"closed": True, "session_id": session_id}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _info(self, sess: BrowserSession) -> dict:
        url = ""
        title = ""
        try:
            url = str(getattr(sess.page, "url", "") or "")
        except Exception:
            pass
        try:
            title = await sess.page.title()
        except Exception:
            title = ""
        return {"page_url": url, "title": title}

    async def _after_action(self, sess: BrowserSession, **extra: Any) -> dict:
        sess.touch()
        info = await self._info(sess)
        tabs = len(sess.pages)
        if tabs > 1:
            info["tabs"] = tabs
        if sess.dialogs:
            info["dialogs"] = sess.dialogs[-3:]
        result = {"ok": True, **info, **extra}
        if sess.blocked:
            result["blocked_requests"] = sess.blocked[-3:]
        return result

    def _element(self, sess: BrowserSession, ref: str) -> Any:
        if not isinstance(ref, str) or not _REF_RE.match(ref.strip()):
            raise WorkerError(
                "stale_ref",
                f"'{ref}' is not a valid element ref (expected e1, e2, ...). "
                "Call browser_snapshot to get the current refs.",
                400,
            )
        ref = ref.strip()
        if sess.refs and ref not in sess.refs:
            raise WorkerError(
                "stale_ref",
                f"element {ref} is not in the current snapshot; call "
                "browser_snapshot again — refs are only valid until the page changes.",
                400,
            )
        handle = sess.page.locator(f'[data-ph-ref="{ref}"]')
        return ref, handle

    # ------------------------------------------------------------------
    # Verbs
    # ------------------------------------------------------------------

    async def navigate(
        self, session_id: str, url: str, timeout_ms: int = DEFAULT_TIMEOUT_MS
    ) -> dict:
        sess = self.get(session_id)
        if not isinstance(url, str) or not url.strip():
            raise WorkerError("invalid_request", "url is required", 400)
        url = url.strip()
        ok, reason = await guard.origin_allowed(url)
        if not ok:
            raise WorkerError(
                "url_not_allowed",
                f"URL is not allowed (private/internal destinations are blocked): {reason}",
                400,
            )
        try:
            await sess.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        except Exception as exc:
            if _is_target_closed(exc):
                raise await self._crash_error(exc) from exc
            if _is_timeout(exc):
                raise WorkerError(
                    "navigation_timeout",
                    f"navigation to {url} did not finish within {timeout_ms} ms",
                    504,
                ) from exc
            raise WorkerError("navigation_failed", f"failed to load {url}: {exc}", 502) from exc
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(sess)

    async def _settle(self, sess: BrowserSession) -> None:
        try:
            await sess.page.wait_for_timeout(300)
        except Exception:
            pass

    async def snapshot(self, session_id: str) -> dict:
        sess = self.get(session_id)
        try:
            elements = await sess.page.evaluate(SNAPSHOT_JS, REF_CAP)
        except Exception as exc:
            raise WorkerError(
                "snapshot_failed", f"could not read the page: {exc}", 502
            ) from exc
        elements = elements if isinstance(elements, list) else []
        text, truncated = snapshot_text(elements, self.snapshot_max_chars)
        digest = snapshot_hash(text)
        sess.refs = {str(e.get("ref")) for e in elements if isinstance(e, dict) and e.get("ref")}
        unchanged = bool(sess.snapshot_digest) and digest == sess.snapshot_digest
        sess.snapshot_digest = digest
        sess.touch()
        info = await self._info(sess)
        if unchanged:
            return {
                "ok": True,
                **info,
                "unchanged": True,
                "elements": len(sess.refs),
                "note": (
                    "the page is unchanged since the previous snapshot; the refs "
                    "from that snapshot are still valid."
                ),
            }
        return {
            "ok": True,
            **info,
            "unchanged": False,
            # Key is ``text`` — the hub tool (and docs/browser-tool.md) read it.
            "text": text,
            "elements": len(sess.refs),
            "truncated": truncated,
            "note": "refs are valid only until the page changes; call "
                    "browser_snapshot again after any navigation or click that "
                    "reloads the page.",
        }

    async def click(
        self, session_id: str, ref: str, timeout_ms: int = DEFAULT_TIMEOUT_MS
    ) -> dict:
        sess = self.get(session_id)
        ref, handle = self._element(sess, ref)
        try:
            await handle.click(timeout=timeout_ms)
        except Exception as exc:
            if _is_timeout(exc):
                raise WorkerError(
                    "element_unavailable",
                    f"element {ref} could not be clicked within {timeout_ms} ms "
                    "(it may be hidden or covered)",
                    504,
                ) from exc
            raise WorkerError(
                "stale_ref",
                f"element {ref} could not be clicked ({exc}); call "
                "browser_snapshot again",
                400,
            ) from exc
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(sess, action="click", ref=ref)

    async def type_text(
        self, session_id: str, ref: str, text: str, submit: bool = False
    ) -> dict:
        sess = self.get(session_id)
        ref, handle = self._element(sess, ref)
        if not isinstance(text, str):
            raise WorkerError("invalid_request", "text must be a string", 400)
        try:
            await handle.fill(text, timeout=DEFAULT_TIMEOUT_MS)
        except Exception as exc:
            raise WorkerError(
                "stale_ref",
                f"element {ref} could not be typed into ({exc}); it must be a "
                "text field or textarea from the current snapshot",
                400,
            ) from exc
        if submit:
            try:
                await handle.press("Enter")
            except Exception:
                pass
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(
            sess, action="type", ref=ref, typed_chars=len(text)
        )

    async def select(
        self, session_id: str, ref: str, value: str
    ) -> dict:
        sess = self.get(session_id)
        ref, handle = self._element(sess, ref)
        try:
            await handle.select_option(value, timeout=DEFAULT_TIMEOUT_MS)
        except Exception as exc:
            raise WorkerError(
                "invalid_request",
                f"could not select '{value}' on {ref}: {exc}",
                400,
            ) from exc
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(sess, action="select", ref=ref, value=value)

    async def press(self, session_id: str, key: str) -> dict:
        sess = self.get(session_id)
        if not isinstance(key, str) or not key.strip():
            raise WorkerError("invalid_request", "key is required", 400)
        try:
            await sess.page.keyboard.press(key.strip())
        except Exception as exc:
            raise WorkerError("invalid_request", f"could not press '{key}': {exc}", 400) from exc
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(sess, action="press", key=key.strip())

    async def scroll(
        self, session_id: str, direction: str = "down", amount: int = 800
    ) -> dict:
        sess = self.get(session_id)
        direction = (direction or "down").strip().lower()
        if direction not in ("down", "up"):
            raise WorkerError(
                "invalid_request", "direction must be 'down' or 'up'", 400
            )
        delta = abs(int(amount or 800))
        if direction == "up":
            delta = -delta
        try:
            await sess.page.mouse.wheel(0, delta)
        except Exception as exc:
            raise WorkerError("invalid_request", f"scroll failed: {exc}", 400) from exc
        await self._settle(sess)
        return await self._after_action(sess, action="scroll", direction=direction)

    async def wait_for(
        self,
        session_id: str,
        selector: str | None = None,
        ms: int | None = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> dict:
        sess = self.get(session_id)
        if selector:
            try:
                await sess.page.wait_for_selector(selector, timeout=timeout_ms)
            except Exception as exc:
                if _is_timeout(exc):
                    raise WorkerError(
                        "wait_timeout",
                        f"selector '{selector}' did not appear within {timeout_ms} ms",
                        504,
                    ) from exc
                raise WorkerError(
                    "invalid_request", f"wait_for '{selector}' failed: {exc}", 400
                ) from exc
        if ms is not None:
            try:
                pause = max(0, min(int(ms), DEFAULT_TIMEOUT_MS))
            except (TypeError, ValueError):
                raise WorkerError("invalid_request", "ms must be an integer", 400)
            await sess.page.wait_for_timeout(pause)
        sess.expire_refs()
        return await self._after_action(sess, action="wait_for")

    async def back(self, session_id: str) -> dict:
        sess = self.get(session_id)
        try:
            await sess.page.go_back(wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
        except Exception as exc:
            if _is_timeout(exc):
                raise WorkerError("navigation_timeout", "going back timed out", 504) from exc
            raise WorkerError("navigation_failed", f"going back failed: {exc}", 502) from exc
        await self._settle(sess)
        sess.expire_refs()
        return await self._after_action(sess, action="back")

    async def screenshot(self, session_id: str, full_page: bool = True) -> dict:
        sess = self.get(session_id)
        try:
            data = await sess.page.screenshot(type="png", full_page=bool(full_page))
        except Exception as exc:
            raise WorkerError("screenshot_failed", f"screenshot failed: {exc}", 502) from exc
        info = await self._after_action(sess, action="screenshot")
        info["image_base64"] = base64.b64encode(data).decode("ascii")
        info["size_bytes"] = len(data)
        return info

    async def tabs(self, session_id: str) -> dict:
        sess = self.get(session_id)
        sess.touch()
        out = []
        active = 0
        for index, page in enumerate(sess.pages):
            try:
                title = await page.title()
            except Exception:
                title = ""
            is_active = page is sess.page
            if is_active:
                active = index
            out.append(
                {
                    "index": index,
                    "url": str(getattr(page, "url", "") or ""),
                    "title": title,
                    "active": is_active,
                }
            )
        return {"ok": True, "tabs": out, "active": active}

    async def select_tab(self, session_id: str, index: int) -> dict:
        sess = self.get(session_id)
        try:
            index = int(index)
        except (TypeError, ValueError):
            raise WorkerError("invalid_request", "index must be an integer", 400)
        if index < 0 or index >= len(sess.pages):
            raise WorkerError(
                "invalid_request",
                f"tab index {index} out of range (0-{len(sess.pages) - 1})",
                400,
            )
        sess.page = sess.pages[index]
        sess.expire_refs()
        try:
            await sess.page.bring_to_front()
        except Exception:
            pass
        return await self._after_action(sess, action="select_tab", index=index)
