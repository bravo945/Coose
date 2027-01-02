"""Maps: a story's grids of places, and the measuring done on them.

A map is a YAML file in Premise/Maps/: a grid of characters where each cell
stands for a stretch of distance chosen for that map (a room in metres, a
region in kilometres, a galaxy in light-years), and a legend saying what each
symbol's shape is meant to be. A map can zoom into one place of a larger one.
Maps are sketches, not the whole world: what they leave out, the narrator may
still invent, and it can mark such places so they stay where they were put.

Language models are poor at reading distances off a grid, so they never see
one. The game measures and tells them in words: "Market: about 80 m north".
Likewise the narrator says where someone ends up in words ("200 m west of
Drastead gate") and the game turns that into a point.

Characters keep their free-text location. Their point on the map is stored
with the location it was given for, so whatever changes the location (a round
change, an admin) makes the game work the point out again from the new text.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml

from . import game

MAPS_DIR = Path("Premise") / "Maps"
EMPTY = ". "              # symbols for open ground
MAX_SIDE = 200            # cells
DEFAULT_WALKING_KMH = 4.5
NEAR_LISTED = 14          # places listed from the character's own map
WIDER_LISTED = 10         # and from each larger map around it
MAX_MARKED = 200          # places the narrator may mark in one story

METRES = {"m": 1.0, "km": 1000.0, "ft": 0.3048, "yd": 0.9144, "mi": 1609.344}
UNIT_NAMES = {
    "m": "m", "metre": "m", "metres": "m", "meter": "m", "meters": "m",
    "km": "km", "kilometre": "km", "kilometres": "km", "kilometer": "km", "kilometers": "km",
    "ft": "ft", "foot": "ft", "feet": "ft", "yd": "yd", "yard": "yd", "yards": "yd",
    "mi": "mi", "mile": "mi", "miles": "mi",
}
DIRECTIONS = ("east", "south-east", "south", "south-west", "west", "north-west", "north", "north-east")
SHORT_DIRECTIONS = {"n": "north", "s": "south", "e": "east", "w": "west", "ne": "north-east", "nw": "north-west",
                    "se": "south-east", "sw": "south-west"}


class MapError(ValueError):
    pass


# --- Maps ---------------------------------------------------------------------

@dataclass(frozen=True)
class Place:
    """One element of a map: a shape made of cells, or a single point the narrator marked."""

    name: str
    what: str = ""
    symbol: str = ""
    barrier: bool = False
    cells: tuple[tuple[int, int], ...] = ()     # (column, row)
    point: tuple[float, float] | None = None    # for marked places, instead of cells

    @property
    def centre(self) -> tuple[float, float]:
        """A point that is really on the shape, as near its middle as possible."""
        if self.point:
            return self.point
        cx = sum(x for x, _ in self.cells) / len(self.cells)
        cy = sum(y for _, y in self.cells) / len(self.cells)
        return min(self.cells, key=lambda c: (c[0] - cx) ** 2 + (c[1] - cy) ** 2)

    def nearest(self, x: float, y: float) -> tuple[float, float]:
        """The closest point of the shape to (x, y); (x, y) itself when it is on the shape."""
        if self.point:
            return self.point
        return min(((min(max(x, cx - .5), cx + .5), min(max(y, cy - .5), cy + .5)) for cx, cy in self.cells),
                   key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2)


@dataclass(frozen=True)
class Map:
    name: str
    size: float             # how much one cell measures, in `unit`
    unit: str
    rows: tuple[str, ...]
    places: tuple[Place, ...]
    inside: str = ""        # the place on a larger map that this one zooms into
    walking_kmh: float = DEFAULT_WALKING_KMH

    @property
    def key(self) -> str:
        """Changes when the grid is resized or rescaled, which makes stored points meaningless."""
        return f"{self.width}x{len(self.rows)}@{self.size:g}{self.unit}"

    @property
    def width(self) -> int:
        return max(len(r) for r in self.rows)

    @property
    def cell(self) -> str:
        return f"{self.size:g} {self.unit}"

    def distance(self, cells: float) -> str:
        """A distance in words, rounded to what a person would say."""
        amount, unit = cells * self.size, self.unit
        if unit in METRES:
            metres = amount * METRES[unit]
            if unit in ("m", "km"):
                amount, unit = (metres / 1000, "km") if metres >= 1000 else (metres, "m")
            else:
                amount, unit = (metres / METRES["mi"], "mi") if metres >= 800 else (metres / METRES["ft"], "ft")
        return f"{_round(amount, whole=unit in ('m', 'ft') and amount >= 1)} {unit}"

    def walk(self, cells: float) -> str:
        """Time on foot in words, or empty when the map isn't measured in a length people walk."""
        if self.unit not in METRES or self.walking_kmh <= 0:
            return ""
        minutes = cells * self.size * METRES[self.unit] / 1000 / self.walking_kmh * 60
        if minutes < 1:
            return "under a minute on foot"
        if minutes < 57.5:
            return f"{round(minutes) if minutes < 10 else 5 * round(minutes / 5)} min on foot"
        hours = round(minutes / 30) / 2
        return f"{hours:g} hour{'s' if hours != 1 else ''} on foot"

    def cells_for(self, amount: float, unit: str) -> float | None:
        """How many cells a distance covers, or None if this map can't measure it."""
        unit = UNIT_NAMES.get(unit.lower(), unit.lower())
        if unit in METRES and self.unit in METRES:
            return amount * METRES[unit] / (self.size * METRES[self.unit])
        return amount / self.size if unit.rstrip("s") == self.unit.lower().rstrip("s") else None


def _round(amount: float, whole: bool = False) -> str:
    """Two significant figures: 83 -> 83, 412 -> 410, 1.26 -> 1.3 (or 1 if `whole`)."""
    if whole and amount < 100:
        return str(round(amount))
    if amount <= 0:
        return "0"
    digits = 1 - math.floor(math.log10(amount))
    return f"{round(amount, digits):g}" if digits > 0 else str(int(round(amount, digits)))


def compass(dx: float, dy: float) -> str:
    """The direction of a step on the grid. The top of a map is north."""
    return DIRECTIONS[round(math.atan2(dy, dx) / (math.pi / 4)) % 8]


def _amount(text, what: str) -> tuple[float, str]:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([^\d\s].*?)\s*", str(text or ""))
    if not m or float(m[1]) <= 0:
        raise MapError(f"{what} must be a number and a unit, like '10 m' or '2 km'")
    return float(m[1]), UNIT_NAMES.get(m[2].lower(), m[2])


def parse_map(raw, default_name: str) -> Map:
    """Build a Map from a map file's YAML. Raises MapError saying what to fix."""
    if not isinstance(raw, dict):
        raise MapError("must be a set of 'key: value' lines")
    size, unit = _amount(raw.get("cell"), "'cell' (what one cell of the grid measures)")
    rows = str(raw.get("grid") or "").rstrip().split("\n")
    if not any(r.strip() for r in rows):
        raise MapError("has no grid")
    if "\t" in "".join(rows):
        raise MapError("the grid has tabs in it; use '.' for empty cells")
    if len(rows) > MAX_SIDE or max(map(len, rows)) > MAX_SIDE:
        raise MapError(f"the grid can be at most {MAX_SIDE} cells on a side")
    cells: dict[str, list[tuple[int, int]]] = {}
    for y, row in enumerate(rows):
        for x, symbol in enumerate(row):
            if symbol not in EMPTY:
                cells.setdefault(symbol, []).append((x, y))
    legend = raw.get("legend") or {}
    if not isinstance(legend, dict):
        raise MapError("'legend' must give each symbol a name")
    places, names = [], set()
    for symbol, entry in legend.items():
        symbol = "~" if symbol is None else str(symbol)  # YAML reads a bare ~ as nothing
        entry = entry if isinstance(entry, dict) else {"name": entry}
        name = " ".join(str(entry.get("name") or "").split())
        if not name:
            raise MapError(f"the legend's '{symbol}' has no name")
        if len(symbol) != 1 or symbol in EMPTY:
            raise MapError(f"the legend's '{symbol}' must be a single character other than '.'")
        if symbol not in cells:
            raise MapError(f"'{symbol}' ({name}) is in the legend but not on the grid")
        if _plain(name) in names:
            raise MapError(f"two symbols are both named '{name}'")
        names.add(_plain(name))
        places.append(Place(name=name, what=" ".join(str(entry.get("what") or "").split()), symbol=symbol,
                            barrier=bool(entry.get("barrier", False)), cells=tuple(cells.pop(symbol))))
    if cells:
        raise MapError("the grid uses symbols the legend doesn't explain: " + " ".join(sorted(cells))
                       + " (put quotes around symbols like '#' in the legend)")
    walking = raw.get("walking_speed")
    speed = DEFAULT_WALKING_KMH
    if walking is not None:
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(km/h|kmh|kph|mph)?\s*", str(walking))
        if not m or float(m[1]) <= 0:
            raise MapError("'walking_speed' must look like '3 km/h'")
        speed = float(m[1]) * (1.609344 if m[2] == "mph" else 1)
    return Map(name=" ".join(str(raw.get("name") or default_name).split()), size=size, unit=unit, rows=tuple(rows),
               places=tuple(places), inside=" ".join(str(raw.get("inside") or "").split()), walking_kmh=speed)


@lru_cache(maxsize=64)
def _read(path: Path, _mtime: int, _size: int) -> Map | str:
    """A map file, or what is wrong with it. Cached until the file changes."""
    try:
        return parse_map(yaml.safe_load(path.read_text(encoding="utf-8")), path.stem)
    except yaml.YAMLError as e:
        return f"is not valid YAML: {e}"
    except (MapError, UnicodeDecodeError) as e:
        return str(e)


def load_maps(story_path: Path) -> tuple[list[Map], list[str]]:
    """The story's usable maps, and a line for each problem found."""
    maps, problems = [], []
    folder = story_path / MAPS_DIR
    files = sorted(p for p in folder.glob("*.y*ml") if p.is_file()) if folder.is_dir() else []
    for path in files:
        stat = path.stat()
        found = _read(path, stat.st_mtime_ns, stat.st_size)
        where = path.relative_to(story_path)
        if isinstance(found, str):
            problems.append(f"{where}: {found}")
        elif any(m.name.lower() == found.name.lower() for m in maps):
            problems.append(f"{where}: another map is already named '{found.name}'")
        else:
            maps.append(found)
    atlas = Atlas(maps)
    for m in maps:
        if m.inside and atlas.parent(m) is None:
            problems.append(f"{MAPS_DIR}: '{m.name}' is inside '{m.inside}', which isn't a place on another map")
        elif any(up is m for up, _ in atlas.above(m)):
            problems.append(f"{MAPS_DIR}: '{m.name}' ends up inside itself")
    return maps, problems


# --- Positions ------------------------------------------------------------------

@dataclass(frozen=True)
class Point:
    map: str
    x: float
    y: float
    rough: bool = False     # worked out from loose wording, or out of date


def _plain(text: str) -> str:
    """Lower-case words only, without possessives or 'the': "Drastead's gate" -> "drastead gate"."""
    text = re.sub(r"['’]s\b", "", text.lower())
    return " ".join(w for w in re.findall(r"\w+", text) if w != "the")


_UNIT = r"(?P<unit>[a-z]+(?:-[a-z]+)?)"
_DIRECTION = (r"(?P<dir>north[- ]?east|north[- ]?west|south[- ]?east|south[- ]?west|north|south|east|west"
              r"|ne|nw|se|sw|n|s|e|w)")
_OFFSET = re.compile(rf"(?:(?P<amount>\d[\d,]*(?:\.\d+)?)\s*{_UNIT}\s+(?:to the\s+)?)?{_DIRECTION}\s+of\s+(?P<name>.+)",
                     re.IGNORECASE)
_AWAY = re.compile(rf"(?P<amount>\d[\d,]*(?:\.\d+)?)\s*{_UNIT}\s+(?:away\s+)?(?:from|outside|off)\s+(?P<name>.+)",
                   re.IGNORECASE)
_LEAD = re.compile(r"^(?:(?:at|in|inside|within|on|by|near|outside|beside|next to)\s+)+", re.IGNORECASE)


def _exit(x: float, y: float, dx: float, dy: float) -> float:
    """How far a line from (0, 0) along (dx, dy) goes until it leaves the cell centred on (x, y); 0 if it misses."""
    enter, leave = 0.0, math.inf
    for middle, step in ((x, dx), (y, dy)):
        if abs(step) < 1e-9:
            if abs(middle) > .5:
                return 0.0
            continue
        sides = sorted(((middle - .5) / step, (middle + .5) / step))
        enter, leave = max(enter, sides[0]), min(leave, sides[1])
    return leave if leave >= enter else 0.0


@dataclass
class Atlas:
    """A story's maps together with the places the narrator has marked on them."""

    maps: list[Map]
    marked: dict[str, list[Place]] = field(default_factory=dict)  # map name -> marked places

    def __bool__(self) -> bool:
        return bool(self.maps)

    def map(self, name: str) -> Map | None:
        return next((m for m in self.maps if m.name == name), None)

    def places(self, m: Map) -> list[Place]:
        return [*m.places, *self.marked.get(m.name, [])]

    def parent(self, m: Map) -> tuple[Map, Place] | None:
        """The larger map this one is part of, and the place on it that this one zooms into."""
        wanted = _plain(m.inside)
        return next(((up, p) for up in self.maps if up is not m for p in up.places
                     if wanted and _plain(p.name) == wanted), None)

    def above(self, m: Map) -> list[tuple[Map, Place]]:
        found: list[tuple[Map, Place]] = []
        up = self.parent(m)
        while up and not any(up[0] is seen for seen, _ in found):
            found.append(up)
            up = self.parent(up[0])
        return found

    def chain(self, at: Point) -> list[Point]:
        """The same position on its own map and on every larger map around it."""
        m = self.map(at.map)
        return [at] + ([Point(up.name, *p.centre, rough=True) for up, p in self.above(m)] if m else [])

    # Words to points

    def _find(self, text: str, origin: Point | None) -> tuple[Map, Place, bool] | None:
        """The place a text names: exactly if possible (True), otherwise the longest name within it (False).
        The maps around `origin` are searched first, its own before the larger ones."""
        nearby = [p.map for p in self.chain(origin)] if origin else []
        maps = sorted(self.maps, key=lambda m: nearby.index(m.name) if m.name in nearby else len(nearby))
        wanted = _plain(_LEAD.sub("", text.strip()))
        candidates = [(m, p, _plain(p.name)) for m in maps for p in self.places(m)]
        exact = next(((m, p) for m, p, name in candidates if name == wanted), None)
        if exact:
            return (*exact, True)
        within = [(m, p, name) for m, p, name in candidates if name and f" {name} " in f" {wanted} "]
        if not within:
            return None
        m, p, _ = max(within, key=lambda c: len(c[2]))  # the first of equals, so the nearest map
        return m, p, False

    def resolve(self, text: str, origin: Point | None = None) -> Point | None:
        """Turn words such as "Drastead gate" or "200 m west of the Den" into a point.
        `origin` is where whoever this is about was before. None if no place on a map is named."""
        text = " ".join(text.split())
        for pattern in (_OFFSET, _AWAY):
            offset = pattern.search(text)
            point = offset and self._offset(offset.groupdict(), origin)
            if point:
                return point
        found = self._find(text, origin)
        if found is None:
            return None
        m, place, exact = found
        x, y = place.centre
        if origin and origin.map == m.name:  # they come in from the side they were on
            ox, oy = origin.x, origin.y
            if place.nearest(ox, oy) == (ox, oy):
                x, y = ox, oy
            elif place.cells:
                x, y = min(place.cells, key=lambda c: (c[0] - ox) ** 2 + (c[1] - oy) ** 2)
        return Point(m.name, x, y, rough=not exact)

    def _offset(self, said: dict, origin: Point | None) -> Point | None:
        found = self._find(said["name"], origin)
        if found is None:
            return None
        m, place, exact = found
        if said["amount"]:
            steps = m.cells_for(float(said["amount"].replace(",", "")), said["unit"])
        else:
            steps = 0.5  # just outside it
        if steps is None:
            return None
        cx, cy = place.centre
        if said.get("dir"):
            word = re.sub(r"(north|south)[- ]?(east|west)", r"\1-\2", said["dir"].lower())
            angle = DIRECTIONS.index(SHORT_DIRECTIONS.get(word, word)) * math.pi / 4
        elif origin and origin.map == m.name and (origin.x, origin.y) != (cx, cy):
            angle = math.atan2(origin.y - cy, origin.x - cx)  # no direction given: the side they were on
            exact = False
        else:
            return None
        dx, dy = math.cos(angle), math.sin(angle)
        # Measure from the shape's edge on that side, not from its middle.
        edge = max((_exit(x - cx, y - cy, dx, dy) for x, y in place.cells), default=0.0)
        return Point(m.name, round(cx + dx * (edge + steps), 3), round(cy + dy * (edge + steps), 3), rough=not exact)

    # Points to words

    def here(self, at: Point) -> Place | None:
        """The place a point is on. Something the narrator marked there wins over the shape under it."""
        m = self.map(at.map)
        if m is None:
            return None
        marked = [p for p in self.marked.get(m.name, []) if math.dist(p.point, (at.x, at.y)) < 0.01]
        return (marked or [p for p in m.places if p.nearest(at.x, at.y) == (at.x, at.y)] or [None])[0]

    def describe(self, at: Point) -> str:
        """Where a point is, from the nearest place: "Drastead gate" or "200 m west of Drastead gate"."""
        m, place = self.map(at.map), self.here(at)
        if place is None:
            place = min(self.places(m), key=lambda p: math.dist(p.nearest(at.x, at.y), (at.x, at.y)), default=None)
            if place is None:
                return f"somewhere on {m.name}"
            nx, ny = place.nearest(at.x, at.y)
            text = (f"{m.distance(math.dist((nx, ny), (at.x, at.y)))} {compass(at.x - nx, at.y - ny)} "
                    f"of {place.name}")
        else:
            text = place.name
        return f"roughly {text}" if at.rough else text

    def _barriers(self, m: Map, a: tuple[float, float], b: tuple[float, float], skip: set[str]) -> list[str]:
        """Barriers a straight line from a to b crosses, in order."""
        by_cell = {c: p.name for p in m.places if p.barrier and p.name not in skip for c in p.cells}
        if not by_cell:
            return []
        steps = max(1, math.ceil(math.dist(a, b) * 8))
        crossed = (by_cell.get((math.floor(a[0] + (b[0] - a[0]) * i / steps + .5),
                                math.floor(a[1] + (b[1] - a[1]) * i / steps + .5))) for i in range(steps + 1))
        return list(dict.fromkeys(name for name in crossed if name))

    def _way(self, m: Map, a: tuple[float, float], b: tuple[float, float], skip: set[str]) -> str:
        cells = math.dist(a, b)
        parts = [f"about {m.distance(cells)} {compass(b[0] - a[0], b[1] - a[1])}", m.walk(cells)]
        crossed = self._barriers(m, a, b, skip)
        if crossed:
            parts.append("on the other side of " + " and ".join(crossed))
        return ", ".join(p for p in parts if p)

    def between(self, a: Point, b: Point) -> str:
        """How far and which way b is from a, on the most detailed map that holds both. Empty if none does."""
        other = {p.map: p for p in self.chain(b)}
        for start in self.chain(a):
            end = other.get(start.map)
            if end is None:
                continue
            m = self.map(start.map)
            if (start.x, start.y) == (end.x, end.y):
                if a.map == b.map:
                    return "at the same spot"
                place = self.here(start)
                return f"somewhere in the same place ({place.name})" if place else "close by"
            skip = {p.name for p in (self.here(start), self.here(end)) if p}
            way = self._way(m, (start.x, start.y), (end.x, end.y), skip)
            return way.replace("about", "roughly", 1) if a.rough or b.rough else way
        return ""

    def around(self, at: Point) -> list[str]:
        """Lines listing what lies around a point: its own map in detail, then the larger ones."""
        lines = []
        for i, p in enumerate(self.chain(at)):
            m = self.map(p.map)
            on = self.here(p)
            if i == 0:
                lines.append(f'On the map "{m.name}":')
                if on and on.what:
                    lines.append(f"- {on.name}: right here. {_short(on.what, 30)}")
            else:
                lines.append(f'On the larger map "{m.name}", measured from {on.name if on else "there"}:')
            rest = sorted(((math.dist(q.nearest(p.x, p.y), (p.x, p.y)), q) for q in self.places(m) if q is not on),
                          key=lambda found: found[0])
            skip = {on.name} if on else set()
            for distance, q in rest[:WIDER_LISTED if i else NEAR_LISTED]:
                way = (self._way(m, (p.x, p.y), q.nearest(p.x, p.y), skip | {q.name}) if distance > 0
                       else "right beside them")
                lines.append(f"- {q.name}: {way}" + (f". {_short(q.what, 12 if i else 20)}" if q.what else ""))
        return lines


def _short(text: str, words: int) -> str:
    split = text.split()
    return text if len(split) <= words else " ".join(split[:words]) + " ..."


# --- A story's live positions -----------------------------------------------------

def _marked_rows(conn: sqlite3.Connection) -> list[dict]:
    return json.loads(game._get(conn, "map_places", "[]"))


def atlas(story_path: Path, conn: sqlite3.Connection) -> Atlas:
    """The story's maps and the places marked on them in play. Empty (falsy) if the story has no maps."""
    found = Atlas(load_maps(story_path)[0])
    for row in _marked_rows(conn) if found else []:
        m = found.map(row["map"])
        if m is None:
            continue
        x, y = row["x"], row["y"]
        if row["key"] != m.key:  # the author resized the map: work the place out again from its words
            again = found.resolve(row["position"])
            if again is None:
                continue
            m, x, y = found.map(again.map), again.x, again.y
        found.marked.setdefault(m.name, []).append(Place(name=row["name"], what=row["what"], point=(x, y)))
    return found


def _stored(a: Atlas, character: game.Character) -> Point | None:
    p = character.position
    m = a.map(p.get("map", "")) if p else None
    return Point(m.name, p["x"], p["y"], p.get("rough", False)) if m and p.get("key") == m.key else None


def locate(a: Atlas, characters: list[game.Character]) -> dict[int, Point]:
    """Each character's point, for those who can be placed. Someone whose location can't be found on a map
    shares the point of anyone with the same location, or else keeps their last one, marked as rough."""
    found: dict[int, Point] = {}
    by_location: dict[str, Point] = {}
    unplaced = []
    for c in characters:
        where = c.location.strip().lower()
        point = _stored(a, c)
        if point is None or c.position["location"] != where:
            point = a.resolve(c.location, origin=point) if where else None
        if point is None:
            unplaced.append(c)
            continue
        found[c.id] = point
        if where and (where not in by_location or by_location[where].rough):
            by_location[where] = point
    for c in unplaced:
        last = _stored(a, c)
        point = by_location.get(c.location.strip().lower()) or (last and Point(last.map, last.x, last.y, rough=True))
        if point:
            found[c.id] = point
    return found


def set_position(conn: sqlite3.Connection, a: Atlas, character_id: int, at: Point) -> None:
    """Put a character at a point, for as long as their location stays what it is now."""
    with game._write_lock, conn:
        row = conn.execute("SELECT location FROM characters WHERE id = ?", (character_id,)).fetchone()
        conn.execute("UPDATE characters SET position = ? WHERE id = ?", (json.dumps(
            {"map": at.map, "x": at.x, "y": at.y, "rough": at.rough, "key": a.map(at.map).key,
             "location": row["location"].strip().lower()}), character_id))


def mark(conn: sqlite3.Connection, a: Atlas, name: str, what: str, at: Point) -> bool:
    """Put a new place on the map. False if there already is one by that name."""
    name = " ".join(name.split())[:80]
    if not _plain(name) or any(_plain(p.name) == _plain(name) for m in a.maps for p in a.places(m)):
        return False
    place = Place(name=name, what=" ".join(what.split())[:300], point=(at.x, at.y))
    with game._write_lock:
        rows = _marked_rows(conn)
        if len(rows) >= MAX_MARKED:
            return False
        rows.append({"name": place.name, "what": place.what, "map": at.map, "x": at.x, "y": at.y,
                     "key": a.map(at.map).key, "position": a.describe(at).removeprefix("roughly ")})
        with conn:
            game._set(conn, "map_places", json.dumps(rows))
    a.marked.setdefault(at.map, []).append(place)
    return True


def unmark(conn: sqlite3.Connection, name: str) -> bool:
    """Take a place marked in play off the map. False if there is none by that name."""
    with game._write_lock:
        rows = _marked_rows(conn)
        kept = [r for r in rows if _plain(r["name"]) != _plain(name)]
        if len(kept) == len(rows):
            return False
        with conn:
            game._set(conn, "map_places", json.dumps(kept))
    return True


def apply_move(conn: sqlite3.Connection, a: Atlas, character_id: int, before: Point | None, position: str,
               new_places: list) -> None:
    """Record where an Action left a character, and any places it added, from the narrator's words.
    `before` is where they were. Words the maps can't place are ignored rather than guessed at."""
    beside = []  # new places with no usable position of their own: where the character ends up
    for place in new_places:
        at = a.resolve(place.position, origin=before) if place.position.strip() else None
        if at:
            mark(conn, a, place.name, place.description, at)
        else:
            beside.append(place)
    after = a.resolve(position, origin=before) if position.strip() else None
    if after:
        set_position(conn, a, character_id, after)
    elif beside:
        character = game.get_character(conn, character_id)
        after = locate(a, [character]).get(character_id)
    for place in beside:
        if after:
            mark(conn, a, place.name, place.description, after)


def describe_for_scene(a: Atlas, name: str, at: Point | None) -> str:
    """The scene's map section for the acting character. Empty if the story has no maps."""
    if not a:
        return ""
    if at is None:
        names = [p.name for m in a.maps for p in a.places(m)]
        return (f"{name} hasn't been placed on a map. If this action makes clear where they are, say so in "
                f"`position`. Places on the maps: {', '.join(names[:40])}")
    last = " (their last known spot; their location has changed since)" if at.rough else ""
    return "\n".join([f"{name} is at: {a.describe(at)}{last}. Distances are straight lines from them.",
                      *a.around(at)])


def describe_for_round(a: Atlas, characters: list[game.Character], travelling: set[int]) -> str:
    """Where everyone is, for a round change, with the surroundings of those in the middle of a skip."""
    if not a:
        return ""
    points = locate(a, characters)
    lines = []
    for c in characters:
        at = points.get(c.id)
        lines.append(f"{c.name}: " + (f'{a.describe(at)}, on the map "{at.map}"' if at else "not on a map"))
        if at and c.id in travelling:
            lines.append(f"From {c.name}'s position:")
            lines += a.around(at)
    return "\n".join(lines)


# --- Drawing ------------------------------------------------------------------------

def drawing(a: Atlas, m: Map, characters: list[game.Character], points: dict[int, Point]) -> dict:
    """What the admin page needs to draw a map: runs of same-coloured cells, marked places and people."""
    runs = []
    for index, place in enumerate(m.places):
        cells = set(place.cells)
        for x, y in sorted(cells, key=lambda c: (c[1], c[0])):
            if (x - 1, y) in cells:
                continue
            end = x
            while (end + 1, y) in cells:
                end += 1
            runs.append({"x": x, "y": y, "width": end - x + 1, "colour": index % 8, "name": place.name})
    groups: dict[tuple[float, float], list[str]] = {}
    for c in characters:
        at = points.get(c.id)
        if at and at.map == m.name:
            groups.setdefault((at.x, at.y), []).append(c.name)
    marked = a.marked.get(m.name, [])
    xs = [0, m.width, *(x for x, _ in groups), *(p.point[0] for p in marked)]
    ys = [0, len(m.rows), *(y for _, y in groups), *(p.point[1] for p in marked)]
    left, top = min(xs) - 1, min(ys) - 1
    return {"map": m, "runs": runs, "marked": marked,
            "people": [{"x": x, "y": y, "names": names} for (x, y), names in groups.items()],
            "legend": [{"name": p.name, "what": p.what, "barrier": p.barrier, "colour": i % 8}
                       for i, p in enumerate(m.places)],
            "box": (left, top, max(xs) - left + 1, max(ys) - top + 1)}
