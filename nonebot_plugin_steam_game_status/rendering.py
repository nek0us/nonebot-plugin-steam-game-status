from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import io
import re
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, Mapping, Optional
from urllib.parse import unquote_to_bytes, urljoin, urlsplit
from urllib.request import url2pathname

from jinja2 import Environment, FileSystemLoader


ImageFormat = Literal["png", "jpeg"]

_render_state_lock = threading.Lock()
_render_loop: Optional[asyncio.AbstractEventLoop] = None
_render_thread: Optional[threading.Thread] = None
_render_semaphore: Optional[asyncio.Semaphore] = None
_image_prefetch_semaphore: Optional[asyncio.Semaphore] = None
_render_stopping = False
_shutdown_complete: Optional[concurrent.futures.Future] = None


async def _initialize_render_loop() -> None:
    global _render_semaphore, _image_prefetch_semaphore
    _render_semaphore = asyncio.Semaphore(2)
    _image_prefetch_semaphore = asyncio.Semaphore(6)


def _render_loop_thread(ready: threading.Event, startup: dict[str, BaseException]) -> None:
    global _render_loop
    loop: Optional[asyncio.AbstractEventLoop] = None
    try:
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        _render_loop = loop
        loop.run_until_complete(_initialize_render_loop())
        ready.set()
        loop.run_forever()
    except BaseException as error:
        if not ready.is_set():
            startup["error"] = error
            ready.set()
        else:
            raise
    finally:
        if loop is not None:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
            loop.close()
        asyncio.set_event_loop(None)
        if not ready.is_set():
            ready.set()


def _ensure_render_loop() -> tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]:
    global _render_loop, _render_thread, _render_semaphore
    with _render_state_lock:
        if _render_stopping:
            raise RuntimeError("HTMLKit renderer is shutting down")
        if _render_loop is None or _render_loop.is_closed() or _render_thread is None or not _render_thread.is_alive():
            ready = threading.Event()
            startup: dict[str, BaseException] = {}
            thread = threading.Thread(
                target=_render_loop_thread,
                args=(ready, startup),
                name="steam-htmlkit-renderer",
                daemon=True,
            )
            _render_thread = thread
            _render_loop = None
            thread.start()
            if not ready.wait(timeout=10):
                raise TimeoutError("timed out starting the HTMLKit renderer loop")
            if "error" in startup:
                _render_thread = None
                _render_loop = None
                _render_semaphore = None
                raise RuntimeError("failed to start the HTMLKit renderer loop") from startup["error"]
        assert _render_loop is not None and _render_semaphore is not None
        return _render_loop, _render_semaphore


async def _shutdown_render_tasks() -> None:
    current = asyncio.current_task()
    tasks = [task for task in asyncio.all_tasks() if task is not current]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _finish_render_shutdown(
    cleanup: concurrent.futures.Future,
    loop: asyncio.AbstractEventLoop,
    thread: threading.Thread,
    complete: concurrent.futures.Future,
) -> None:
    global _render_loop, _render_thread, _render_semaphore, _image_prefetch_semaphore
    global _render_stopping, _shutdown_complete
    error: Optional[BaseException] = None
    try:
        cleanup.result()
    except BaseException as caught:
        error = caught
    try:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
    except BaseException as caught:
        error = error or caught
    with _render_state_lock:
        _render_loop = None
        _render_thread = None
        _render_semaphore = None
        _image_prefetch_semaphore = None
        _render_stopping = False
        _shutdown_complete = None
    if error is None:
        complete.set_result(None)
    else:
        complete.set_exception(error)


def _begin_render_shutdown() -> Optional[concurrent.futures.Future]:
    """Acquire lifecycle state off the owner loop and start shared cleanup."""
    global _render_loop, _render_thread, _render_semaphore, _image_prefetch_semaphore
    global _render_stopping, _shutdown_complete
    with _render_state_lock:
        if _render_stopping and _shutdown_complete is not None:
            complete = _shutdown_complete
        else:
            complete = None
        loop, thread = _render_loop, _render_thread
        if complete is None and (loop is None or thread is None or not thread.is_alive()):
            _render_loop = None
            _render_thread = None
            _render_semaphore = None
            _image_prefetch_semaphore = None
            return None
        if complete is None:
            assert loop is not None and thread is not None
            _render_stopping = True
            complete = concurrent.futures.Future()
            _shutdown_complete = complete
            cleanup = asyncio.run_coroutine_threadsafe(_shutdown_render_tasks(), loop)
            threading.Thread(
                target=_finish_render_shutdown,
                args=(cleanup, loop, thread, complete),
                name="steam-htmlkit-shutdown",
                daemon=True,
            ).start()
    return complete


async def shutdown_rendering() -> None:
    """Stop the dedicated HTMLKit loop; it is recreated on the next render."""
    # Startup holds the state lock while waiting for its worker to become ready.
    # Waiting for that lock must not stall the Bot's loop. Shield submission as
    # well as completion so a cancelled caller cannot abandon shutdown before
    # the helper has acquired the lock and launched cleanup.
    complete = await asyncio.shield(asyncio.to_thread(_begin_render_shutdown))
    if complete is not None:
        await asyncio.shield(asyncio.wrap_future(complete))


def _bridge_to_owner_loop(
    owner_loop: asyncio.AbstractEventLoop,
    callback,
):
    async def invoke(*args, **kwargs):
        coroutine = callback(*args, **kwargs)
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, owner_loop)
        except RuntimeError:
            coroutine.close()
            raise
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            future.cancel()
            raise

    return invoke


def _validate_render_options(
    width: int,
    image_format: ImageFormat,
    quality: int,
    device_scale_factor: float,
    timeout_ms: int,
) -> None:
    if width <= 0:
        raise ValueError("width must be positive")
    if image_format not in ("png", "jpeg"):
        raise ValueError("image_format must be 'png' or 'jpeg'")
    if not 0 <= quality <= 100:
        raise ValueError("quality must be between 0 and 100")
    if device_scale_factor <= 0:
        raise ValueError("device_scale_factor must be positive")
    if timeout_ms <= 0:
        raise ValueError("timeout_ms must be positive")


def _debug_fetch_failure(url: str, error: object) -> None:
    try:
        from nonebot.log import logger

        logger.debug(f"渲染资源获取失败，url:{url}，error:{error}")
    except Exception:
        # Resource lookup is best-effort and must not become a rendering failure.
        pass


async def fetch_image_bytes(url: str) -> Optional[bytes]:
    """Fetch a renderer image resource, routing HTTP through the plugin client."""
    try:
        if url[:5].lower() == "data:":
            header, separator, payload = url.partition(",")
            if not separator:
                return None
            metadata = header[5:].lower().split(";")
            if "base64" in metadata:
                return base64.b64decode(payload, validate=True)
            return unquote_to_bytes(payload)

        parsed = urlsplit(url)
        if parsed.scheme.lower() == "file":
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                file_url_path = f"//{parsed.netloc}{parsed.path}"
            else:
                file_url_path = parsed.path
            file_path = Path(url2pathname(file_url_path))
            return await asyncio.to_thread(file_path.read_bytes)

        if parsed.scheme.lower() in {"http", "https"}:
            from nonebot.internal.driver import Request
            from .model import SafeResponse
            from .utils import http_client

            async with http_client() as client:
                response = SafeResponse(await client.request(Request("GET", url, timeout=10)))
            if response.status_code != 200 or not isinstance(response.content, bytes):
                _debug_fetch_failure(url, f"HTTP status {response.status_code}")
                return None
            return response.content

        _debug_fetch_failure(url, "unsupported URL scheme")
        return None
    except Exception as error:
        _debug_fetch_failure(url, error)
        return None


async def _fetch_css_text(url: str) -> Optional[str]:
    content = await fetch_image_bytes(url)
    if content is None:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        _debug_fetch_failure(url, error)
        return None


_CSS_DIMENSION_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([+-]?(?:(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?))px\b",
    re.IGNORECASE,
)


def _skip_css_comment_or_string(text: str, index: int) -> Optional[int]:
    """Return the index after a CSS comment/string beginning at index."""
    if text.startswith("/*", index):
        end = text.find("*/", index + 2)
        return len(text) if end < 0 else end + 2
    if index < len(text) and text[index] in "\"'":
        quote = text[index]
        index += 1
        while index < len(text):
            if text[index] == "\\":
                index += 2
            elif text[index] == quote:
                return index + 1
            else:
                index += 1
        return len(text)
    return None


def _skip_css_url(text: str, index: int) -> Optional[int]:
    if text[index:index + 4].lower() != "url(":
        return None
    depth = 1
    cursor = index + 4
    while cursor < len(text) and depth:
        skipped = _skip_css_comment_or_string(text, cursor)
        if skipped is not None:
            cursor = skipped
            continue
        if text[cursor] == "\\":
            cursor += 2
            continue
        if text[cursor] == "(":
            depth += 1
        elif text[cursor] == ")":
            depth -= 1
        cursor += 1
    return cursor


def _scale_css_value(value: str) -> str:
    """Convert CSS pixel dimensions to equivalent 0.75pt dimensions."""
    parts: list[str] = []
    cursor = 0
    while cursor < len(value):
        skipped = _skip_css_comment_or_string(value, cursor)
        if skipped is None:
            skipped = _skip_css_url(value, cursor)
        if skipped is not None:
            parts.append(value[cursor:skipped])
            cursor = skipped
            continue
        match = _CSS_DIMENSION_RE.match(value, cursor)
        if match:
            try:
                converted = Decimal(match.group(1)) * Decimal("0.75")
                rendered = format(converted, "f")
                if "." in rendered:
                    rendered = rendered.rstrip("0").rstrip(".")
                if rendered in {"", "-"}:
                    rendered += "0"
                parts.append(f"{rendered}pt")
            except InvalidOperation:
                parts.append(match.group(0))
            cursor = match.end()
            continue
        parts.append(value[cursor])
        cursor += 1
    return "".join(parts)


def _find_css_delimiter(text: str, start: int, delimiters: str) -> Optional[int]:
    cursor = start
    paren_depth = 0
    bracket_depth = 0
    while cursor < len(text):
        skipped = _skip_css_comment_or_string(text, cursor)
        if skipped is None:
            skipped = _skip_css_url(text, cursor)
        if skipped is not None:
            cursor = skipped
            continue
        char = text[cursor]
        if char == "(":
            paren_depth += 1
        elif char == ")":
            paren_depth = max(0, paren_depth - 1)
        elif char == "[":
            bracket_depth += 1
        elif char == "]":
            bracket_depth = max(0, bracket_depth - 1)
        elif char in delimiters and paren_depth == 0 and bracket_depth == 0:
            return cursor
        cursor += 1
    return None


def _scale_css_declarations(declarations: str) -> str:
    output: list[str] = []
    start = 0
    while start < len(declarations):
        end = _find_css_delimiter(declarations, start, ";}")
        if end is None:
            end = len(declarations)
            delimiter = ""
        else:
            delimiter = declarations[end]
        declaration = declarations[start:end]
        colon = _find_css_delimiter(declaration, 0, ":")
        if colon is not None:
            declaration = declaration[:colon + 1] + _scale_css_value(declaration[colon + 1:])
        output.append(declaration + delimiter)
        start = end + 1
        if delimiter == "}":
            # This is an unusual nested rule; leave its remainder to the
            # stylesheet parser rather than interpreting selectors as values.
            output.append(declarations[start:])
            break
    return "".join(output)


def _find_css_open_brace(text: str, start: int) -> Optional[int]:
    cursor = start
    while cursor < len(text):
        skipped = _skip_css_comment_or_string(text, cursor)
        if skipped is None:
            skipped = _skip_css_url(text, cursor)
        if skipped is not None:
            cursor = skipped
            continue
        if text[cursor] == "{":
            return cursor
        cursor += 1
    return None


def _find_css_close_brace(text: str, start: int) -> Optional[int]:
    depth = 1
    cursor = start
    while cursor < len(text):
        skipped = _skip_css_comment_or_string(text, cursor)
        if skipped is None:
            skipped = _skip_css_url(text, cursor)
        if skipped is not None:
            cursor = skipped
            continue
        if text[cursor] == "{":
            depth += 1
        elif text[cursor] == "}":
            depth -= 1
            if depth == 0:
                return cursor
        cursor += 1
    return None


def _scale_stylesheet(css: str) -> str:
    output: list[str] = []
    cursor = 0
    while cursor < len(css):
        open_brace = _find_css_open_brace(css, cursor)
        if open_brace is None:
            output.append(css[cursor:])
            break
        close_brace = _find_css_close_brace(css, open_brace + 1)
        if close_brace is None:
            output.append(css[cursor:])
            break
        prelude = css[cursor:open_brace]
        if prelude.lstrip().startswith("@"):
            prelude = _scale_css_value(prelude)
        body = css[open_brace + 1:close_brace]
        has_nested_block = _find_css_open_brace(body, 0) is not None
        transformed_body = _scale_stylesheet(body) if has_nested_block else _scale_css_declarations(body)
        output.extend((prelude, "{", transformed_body, "}"))
        cursor = close_brace + 1
    return "".join(output)


def _scale_numeric_attribute(value: object, factor: float) -> object:
    if not isinstance(value, (str, int, float)):
        return value
    raw = str(value)
    try:
        scaled = Decimal(raw) * Decimal(str(factor))
    except InvalidOperation:
        return value
    if not scaled.is_finite():
        return value
    rendered = format(scaled, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def _scale_html_markup(html: str, factor: float, base_url: str) -> tuple[str, list[str]]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for style_tag in soup.find_all("style"):
        if style_tag.string is not None:
            style_tag.string.replace_with(_scale_stylesheet(str(style_tag.string)))
        else:
            for child in style_tag.find_all(string=True):
                child.replace_with(_scale_stylesheet(str(child)))
    for tag in soup.find_all(True):
        if tag.has_attr("style"):
            tag["style"] = _scale_css_declarations(str(tag["style"]))
        for attr in ("width", "height"):
            if tag.has_attr(attr):
                tag[attr] = _scale_numeric_attribute(tag[attr], factor)
    image_urls = []
    for image in soup.find_all("img"):
        if "width" not in image.attrs and "height" not in image.attrs:
            src = image.get("src")
            if isinstance(src, str) and src:
                image_urls.append(urljoin(base_url, src))
    return str(soup), list(dict.fromkeys(image_urls))


def _scale_intrinsic_image_bytes(image_bytes: bytes, factor: float) -> bytes:
    """Scale only an intrinsic-size image resource for the high-DPI renderer."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as image:
            image.load()
            if image.width <= 0 or image.height <= 0:
                return image_bytes
            target_size = (max(1, round(image.width * factor)), max(1, round(image.height * factor)))
            if target_size == image.size:
                return image_bytes
            scaled = image.resize(target_size, Image.Resampling.LANCZOS)
            output = io.BytesIO()
            if scaled.mode == "P":
                # Preserve palette transparency when the source is indexed PNG/GIF.
                scaled.save(output, format="PNG", transparency=image.info.get("transparency"))
            elif scaled.mode in {"1", "L", "LA", "RGB", "RGBA", "I", "I;16", "F"}:
                if scaled.mode in {"I", "I;16", "F"}:
                    scaled = scaled.convert("RGBA")
                scaled.save(output, format="PNG")
            else:
                scaled.convert("RGBA").save(output, format="PNG")
            return output.getvalue()
    except Exception:
        return image_bytes


async def html_to_image(
    html: str,
    *,
    width: int = 500,
    base_url: str = "",
    image_format: ImageFormat = "png",
    quality: int = 90,
    device_scale_factor: float = 2.0,
    timeout_ms: int = 30000,
) -> bytes:
    """Render HTML through HTMLKit and return encoded PNG/JPEG bytes."""
    _validate_render_options(width, image_format, quality, device_scale_factor, timeout_ms)

    # Import in the caller context: HTMLKit obtains its NoneBot driver during
    # import. Only its rendering coroutine is moved to the isolated loop.
    from nonebot_plugin_htmlkit import html_to_pic

    owner_loop = asyncio.get_running_loop()
    render_loop, render_semaphore = await asyncio.to_thread(_ensure_render_loop)
    bridge_image_fetch = _bridge_to_owner_loop(owner_loop, fetch_image_bytes)
    bridge_css_fetch = _bridge_to_owner_loop(owner_loop, _fetch_css_text)

    async def render() -> bytes:
        async with render_semaphore:
            rendered_html = html
            prefetched_images: dict[str, Optional[bytes]] = {}
            if device_scale_factor != 1:
                rendered_html, image_urls = await asyncio.to_thread(
                    _scale_html_markup, html, device_scale_factor, base_url
                )
                prefetch_semaphore = _image_prefetch_semaphore
                assert prefetch_semaphore is not None

                async def prefetch_image(url: str) -> None:
                    async with prefetch_semaphore:
                        try:
                            image_bytes = await bridge_image_fetch(url)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            prefetched_images[url] = None
                            return
                        if not isinstance(image_bytes, bytes):
                            prefetched_images[url] = None
                            return
                        prefetched_images[url] = await asyncio.to_thread(
                            _scale_intrinsic_image_bytes, image_bytes, device_scale_factor
                        )

                if image_urls:
                    await asyncio.gather(*(prefetch_image(url) for url in image_urls))

            async def htmlkit_image_fetch(url: str) -> Optional[bytes]:
                if url in prefetched_images:
                    return prefetched_images[url]
                return await bridge_image_fetch(url)

            async def htmlkit_css_fetch(url: str) -> Optional[str]:
                stylesheet = await bridge_css_fetch(url)
                if stylesheet is None or device_scale_factor == 1:
                    return stylesheet
                return await asyncio.to_thread(_scale_stylesheet, stylesheet)

            result = await html_to_pic(
                html=rendered_html,
                base_url=base_url,
                dpi=96 * device_scale_factor,
                max_width=width * device_scale_factor,
                device_height=600 * device_scale_factor,
                default_font_size=12,
                allow_refit=False,
                image_format=image_format,
                jpeg_quality=quality,
                native_data_scheme=False,
                img_fetch_fn=htmlkit_image_fetch,
                css_fetch_fn=htmlkit_css_fetch,
            )
            if not isinstance(result, bytes):
                raise TypeError("HTMLKit renderer must return image bytes")
            return result

    future = asyncio.run_coroutine_threadsafe(render(), render_loop)
    try:
        return await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout_ms / 1000)
    except asyncio.CancelledError:
        future.cancel()
        raise


async def template_to_image(
    template_path: str | Path,
    template_name: str,
    templates: Mapping,
    *,
    width: int,
    image_format: ImageFormat = "png",
    quality: int = 90,
    device_scale_factor: float = 2.0,
    timeout_ms: int = 30000,
) -> bytes:
    """Render a Jinja2 template with autoescaping through HTMLKit."""
    _validate_render_options(width, image_format, quality, device_scale_factor, timeout_ms)

    async def render_template() -> bytes:
        resolved_path = Path(template_path).resolve()
        environment = Environment(
            loader=FileSystemLoader(str(resolved_path)),
            autoescape=True,
            enable_async=True,
        )
        template = environment.get_template(template_name)
        rendered_html = await template.render_async(**dict(templates))
        return await html_to_image(
            rendered_html,
            width=width,
            base_url=resolved_path.as_uri().rstrip("/") + "/",
            image_format=image_format,
            quality=quality,
            device_scale_factor=device_scale_factor,
            timeout_ms=timeout_ms,
        )

    return await asyncio.wait_for(render_template(), timeout=timeout_ms / 1000)
