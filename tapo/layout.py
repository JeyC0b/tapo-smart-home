"""Free places in the 12-column grid of the home page."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .db import TxConn
from .util import parse_json

COLS = 12
Query = Callable[[str], Awaitable[list[dict[str, Any]]]]


def overlaps(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def find_slot(tiles: list[tuple[int, int, int, int]], w: int, h: int, start_y: int = 0) -> tuple[int, int]:
    """First (x, y) from the top left where a w×h tile overlaps none of `tiles` (x, y, w, h)."""
    bottom = max((y + th for _, y, _, th in tiles), default=0)
    for y in range(start_y, bottom + 1):
        for x in range(COLS - w + 1):
            if not any(overlaps((x, y, w, h), t) for t in tiles):
                return x, y
    return 0, max(bottom, start_y)


_VISIBLE = {"app_devices": "on_home = 1 AND excluded = 0", "app_widgets": "on_home = 1 AND enabled = 1"}


def default_size(kind: str, title: str | None = None, config: dict[str, Any] | None = None) -> tuple[int, int]:
    """Size of a widget that is put on the home page for the first time."""
    if kind == "line":
        return 12, 2 if title and (config or {}).get("show_title") is not False else 1
    return {"chart": (6, 6), "spacer": (4, 1)}.get(kind, (4, 4))


async def settle(c: TxConn, table: str, row_id: int) -> None:
    """A tile that just became visible must not cover another one: move it to a free place if it does.

    A widget that never had a place gets a size that suits its kind.
    """
    rows = await c.q(f"""SELECT home_x AS x, home_y AS y, home_width AS w, home_height AS h
                           FROM {table} WHERE id = %s AND {_VISIBLE[table]}""", (row_id,))
    if not rows:
        return
    me = rows[0]
    x, y, w, h = int(me["x"]), int(me["y"]), int(me["w"]), int(me["h"])
    others: list[tuple[int, int, int, int]] = []
    for t, visible in _VISIBLE.items():
        others += [(int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"])) for r in await c.q(
            f"SELECT home_x AS x, home_y AS y, home_width AS w, home_height AS h FROM {t} WHERE {visible}"
            + (" AND id <> %s" if t == table else ""), (row_id,) if t == table else None)]
    fresh = table == "app_widgets" and (x, y, w, h) == (0, 0, 4, 2)  # the column defaults
    if fresh:
        widget = (await c.q("SELECT kind, title, config FROM app_widgets WHERE id = %s", (row_id,)))[0]
        w, h = default_size(widget["kind"], widget["title"], parse_json(widget["config"], {}))
    if fresh or any(overlaps((x, y, w, h), o) for o in others):
        x, y = find_slot(others, w, h)
        await c.execute(f"UPDATE {table} SET home_x = %s, home_y = %s, home_width = %s, home_height = %s WHERE id = %s",
                        (x, y, w, h, row_id))


async def free_slot(query: Query, w: int, h: int, *, below: bool = False) -> tuple[int, int]:
    """A free place on the home page; `below` keeps clear of the gaps in an arrangement made by hand.

    With `below`, tiles that were appended the same way fill a row before the next one starts.
    """
    rows = await query(
        """SELECT home_x AS x, home_y AS y, home_width AS w, home_height AS h
             FROM app_devices WHERE on_home = 1 AND excluded = 0
           UNION ALL
           SELECT home_x, home_y, home_width, home_height FROM app_widgets WHERE on_home = 1 AND enabled = 1"""
    )
    tiles = [(int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"])) for r in rows]
    if not below or not tiles:
        return find_slot(tiles, w, h)
    # The last row counts as open while it holds nothing but tiles of this size.
    bottom = max(y + th for _, y, _, th in tiles)
    reaching_in = [t for t in tiles if t[1] + t[3] > bottom - h]
    open_row = all(t[1] == bottom - h and t[2:] == (w, h) for t in reaching_in)
    return find_slot(tiles, w, h, start_y=bottom - h if open_row else bottom)
