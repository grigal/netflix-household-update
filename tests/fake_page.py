"""A small in-memory stand-in for Playwright's Page and Locator.

It supports only what src/browser.py uses: a page is a set of elements keyed by
CSS selector, plus the body text. Selector lists ("a, b") match the first
listed selector that is present, like Playwright's `.first` does for these pages.
Real Chromium is exercised by scripts/smoke_test.py in CI.
"""

from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Element:
    text: str = ""
    attrs: dict = field(default_factory=dict)
    on_click: Callable[["FakePage"], None] | None = None
    clicks: int = 0
    value: str | None = None


@dataclass
class Screen:
    """What a URL shows: elements by selector and the page's body text."""

    elements: dict = field(default_factory=dict)
    body: str = ""


class FakeLocator:
    def __init__(self, page: "FakePage", selector: str):
        self._page = page
        self._selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    def _element(self) -> Element | None:
        for selector in self._selector.split(","):
            element = self._page.screen.elements.get(selector.strip())
            if element is not None:
                return element
        return None

    def _require(self) -> Element:
        element = self._element()
        if element is None:
            raise TimeoutError(f"waiting for {self._selector}")
        return element

    async def count(self) -> int:
        return 1 if self._element() else 0

    async def wait_for(self, state: str = "visible", timeout: float = 0) -> None:
        self._require()

    async def inner_text(self) -> str:
        if self._selector == "body":
            return self._page.screen.body
        return self._require().text

    async def click(self) -> None:
        element = self._require()
        element.clicks += 1
        if element.on_click:
            element.on_click(self._page)

    async def fill(self, value: str) -> None:
        self._require().value = value

    async def get_attribute(self, name: str) -> str | None:
        return self._require().attrs.get(name)


class FakePage:
    """Page whose content is looked up by URL in `routes` on every goto()."""

    def __init__(self, routes: dict | None = None, url: str = "about:blank"):
        self.routes = routes or {}
        self.url = url
        self.screen = self.routes.get(url, Screen())
        self.visited: list[str] = []
        self.closed = False
        self.summary: dict = {"title": "t", "headings": [], "buttons": [], "inputs": [],
                              "data_uia": [], "text": ""}
        self.wait_for_url_error: Exception | None = None
        self.load_state_error: Exception | None = None

    def show(self, url: str) -> None:
        """Navigate without recording a visit (e.g. a redirect after login)."""
        self.url = url
        self.screen = self.routes.get(url, Screen())

    async def goto(self, url: str, **kwargs) -> None:
        self.visited.append(url)
        self.show(url)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    async def wait_for_url(self, predicate, timeout: float = 0) -> None:
        if self.wait_for_url_error:
            raise self.wait_for_url_error

    async def wait_for_load_state(self, state: str = "load", timeout: float = 0) -> None:
        if self.load_state_error:
            raise self.load_state_error

    async def evaluate(self, script: str) -> dict:
        return self.summary

    async def screenshot(self, path: str) -> None:
        with open(path, "wb") as f:
            f.write(b"png")

    async def content(self) -> str:
        return f"<html><body>{self.screen.body}</body></html>"

    async def close(self) -> None:
        self.closed = True


class FakeContext:
    def __init__(self, page: FakePage):
        self.page = page

    async def new_page(self) -> FakePage:
        return self.page
