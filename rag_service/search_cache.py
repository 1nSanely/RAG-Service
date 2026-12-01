import json
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class RunSearchView:
    parse_run_id: str
    preview_uri: str
    elements_by_id: dict[str, dict]
    slide_paragraphs: dict[int, tuple[dict, ...]]
    approx_bytes: int

    @classmethod
    def from_snapshot(cls, run_id: str, raw: str) -> "RunSearchView":
        snapshot = json.loads(raw)
        elements = {element["id"]: element for element in snapshot["elements"]}
        slides = defaultdict(list)
        for element in elements.values():
            if element["type"] != "paragraph":
                continue
            positions = {}
            for location in element["locations"]:
                if location["kind"] == "slide":
                    positions.setdefault(location["slide"], location["bbox"] or (1, 1, 1, 1))
            for slide, bbox in positions.items():
                slides[slide].append(((bbox[1], bbox[0], element["order"]), element))
        paragraphs = {slide: tuple(element for _, element in sorted(items, key=lambda item: item[0]))
                      for slide, items in slides.items()}
        # Python containers and the indexes typically take several times the serialized size.
        return cls(run_id, snapshot["outputs"]["preview"], elements, paragraphs, len(raw.encode("utf-8")) * 4)


class RunSearchCache:
    def __init__(self, max_runs: int, max_bytes: int):
        self.max_runs = max_runs
        self.max_bytes = max_bytes
        self._size = 0
        self._entries: OrderedDict[str, tuple[str, RunSearchView]] = OrderedDict()
        self._lock = threading.Lock()
        self._load_locks = tuple(threading.Lock() for _ in range(32))
        self._invalidation_version = 0

    def _get(self, run_id: str, revision: str) -> RunSearchView | None:
        entry = self._entries.get(run_id)
        if entry and entry[0] == revision:
            self._entries.move_to_end(run_id)
            return entry[1]
        return None

    def get_or_load(self, run_id: str, revision: str, load: Callable[[], str | None]) -> RunSearchView | None:
        if not self.max_runs or not self.max_bytes:
            raw = load()
            return RunSearchView.from_snapshot(run_id, raw) if raw else None
        with self._lock:
            if view := self._get(run_id, revision):
                return view
        # Coalesce cold loads without retaining a separate lock for every run.
        with self._load_locks[hash(run_id) % len(self._load_locks)]:
            with self._lock:
                if view := self._get(run_id, revision):
                    return view
                version = self._invalidation_version
            raw = load()
            if not raw:
                return None
            view = RunSearchView.from_snapshot(run_id, raw)
            if view.approx_bytes <= self.max_bytes:
                with self._lock:
                    if version == self._invalidation_version:
                        self._discard(run_id)
                        self._entries[run_id] = (revision, view)
                        self._size += view.approx_bytes
                        while len(self._entries) > self.max_runs or self._size > self.max_bytes:
                            _, (_, evicted) = self._entries.popitem(last=False)
                            self._size -= evicted.approx_bytes
            return view

    def _discard(self, run_id: str) -> None:
        entry = self._entries.pop(run_id, None)
        if entry:
            self._size -= entry[1].approx_bytes

    def invalidate(self, run_ids: Iterable[str]) -> None:
        run_ids = tuple(run_ids)
        if run_ids:
            with self._lock:
                self._invalidation_version += 1
                for run_id in run_ids:
                    self._discard(run_id)
