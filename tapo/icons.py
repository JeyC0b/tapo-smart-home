"""Icon set (24×24, stroke = currentColor) shared by the templates and the browser."""

from __future__ import annotations

from markupsafe import Markup

ICONS: dict[str, str] = {
    "home": "<path d=\"M3 11l9-8 9 8\"/><path d=\"M5 10v10h14V10\"/><path d=\"M9 20v-6h6v6\"/>",
    "devices": "<rect x=\"3\" y=\"6\" width=\"18\" height=\"13\" rx=\"2\"/><path d=\"M8 19v2M16 19v2M3 15h18\"/>",
    "rules": "<circle cx=\"12\" cy=\"12\" r=\"3\"/><path d=\"M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1A1.7 1.7 0 0 0 9 19.4a1.7 1.7 0 0 0-1.8.3l-.1.1A2 2 0 1 1 4.3 17l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1A1.7 1.7 0 0 0 4.6 9a1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z\"/>",
    "hubs": "<circle cx=\"12\" cy=\"12\" r=\"2\"/><path d=\"M16.2 7.8a6 6 0 0 1 0 8.5M7.8 16.2a6 6 0 0 1 0-8.5\"/><path d=\"M19 5a10 10 0 0 1 0 14M5 19A10 10 0 0 1 5 5\"/>",
    "logs": "<path d=\"M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z\"/><polyline points=\"14 2 14 8 20 8\"/><line x1=\"8\" y1=\"13\" x2=\"16\" y2=\"13\"/><line x1=\"8\" y1=\"17\" x2=\"13\" y2=\"17\"/>",
    "settings": "<path d=\"M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z\"/><path d=\"M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1A2 2 0 1 1 4.3 17l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8L4.3 7a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1.1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z\"/>",
    "sun": "<circle cx=\"12\" cy=\"12\" r=\"4\"/><path d=\"M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41\"/>",
    "moon": "<path d=\"M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z\"/>",
    "refresh": "<path d=\"M21 12a9 9 0 1 1-3-6.7L21 8\"/><path d=\"M21 3v5h-5\"/>",
    "plus": "<line x1=\"12\" y1=\"5\" x2=\"12\" y2=\"19\"/><line x1=\"5\" y1=\"12\" x2=\"19\" y2=\"12\"/>",
    "minus": "<line x1=\"5\" y1=\"12\" x2=\"19\" y2=\"12\"/>",
    "trash": "<polyline points=\"3 6 5 6 21 6\"/><path d=\"M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6\"/><path d=\"M10 11v6M14 11v6M9 6V4a2 2 0 0 1 2-2h2a2 2 0 0 1 2 2v2\"/>",
    "edit": "<path d=\"M12 20h9\"/><path d=\"M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z\"/>",
    "eye": "<path d=\"M1 12s4-8 11-8 11 8 11 8-4 8-11 8S1 12 1 12z\"/><circle cx=\"12\" cy=\"12\" r=\"3\"/>",
    "eye-off": "<path d=\"M17.94 17.94A10.94 10.94 0 0 1 12 20c-7 0-11-8-11-8a19.6 19.6 0 0 1 5.06-5.94\"/><path d=\"M9.9 4.24A11 11 0 0 1 12 4c7 0 11 8 11 8a19.5 19.5 0 0 1-2.16 3.19\"/><path d=\"M14.12 14.12a3 3 0 1 1-4.24-4.24\"/><line x1=\"1\" y1=\"1\" x2=\"23\" y2=\"23\"/>",
    "arrow-up": "<line x1=\"12\" y1=\"19\" x2=\"12\" y2=\"5\"/><polyline points=\"5 12 12 5 19 12\"/>",
    "arrow-down": "<line x1=\"12\" y1=\"5\" x2=\"12\" y2=\"19\"/><polyline points=\"19 12 12 19 5 12\"/>",
    "check": "<polyline points=\"20 6 9 17 4 12\"/>",
    "x": "<line x1=\"18\" y1=\"6\" x2=\"6\" y2=\"18\"/><line x1=\"6\" y1=\"6\" x2=\"18\" y2=\"18\"/>",
    "bulb": "<path d=\"M9 18h6\"/><path d=\"M10 21h4\"/><path d=\"M12 3a7 7 0 0 1 4 12.7c-.7.6-1 1.4-1 2.3H9c0-.9-.3-1.7-1-2.3A7 7 0 0 1 12 3z\"/>",
    "plug": "<path d=\"M9 2v6M15 2v6\"/><path d=\"M5 8h14v3a7 7 0 0 1-14 0z\"/><path d=\"M12 15v7\"/>",
    "switch": "<rect x=\"2\" y=\"7\" width=\"20\" height=\"10\" rx=\"5\"/><circle cx=\"16\" cy=\"12\" r=\"3\" fill=\"currentColor\"/>",
    "fan": "<circle cx=\"12\" cy=\"12\" r=\"2\"/><path d=\"M12 2a4 4 0 0 1 4 4c0 2-2 3-4 6 0-3-2-4-2-6a2 2 0 0 1 2-4z\"/><path d=\"M22 12a4 4 0 0 1-4 4c-2 0-3-2-6-4 3 0 4-2 6-2a2 2 0 0 1 4 2z\"/><path d=\"M12 22a4 4 0 0 1-4-4c0-2 2-3 4-6 0 3 2 4 2 6a2 2 0 0 1-2 4z\"/><path d=\"M2 12a4 4 0 0 1 4-4c2 0 3 2 6 4-3 0-4 2-6 2a2 2 0 0 1-4-2z\"/>",
    "strip": "<rect x=\"2\" y=\"9\" width=\"20\" height=\"6\" rx=\"2\"/><circle cx=\"7\" cy=\"12\" r=\"0.8\" fill=\"currentColor\"/><circle cx=\"12\" cy=\"12\" r=\"0.8\" fill=\"currentColor\"/><circle cx=\"17\" cy=\"12\" r=\"0.8\" fill=\"currentColor\"/>",
    "button": "<circle cx=\"12\" cy=\"12\" r=\"9\"/><circle cx=\"12\" cy=\"12\" r=\"4\"/>",
    "hub": "<rect x=\"3\" y=\"13\" width=\"18\" height=\"8\" rx=\"2\"/><path d=\"M7 13V8a5 5 0 0 1 10 0v5\"/><circle cx=\"8\" cy=\"17\" r=\"0.8\" fill=\"currentColor\"/><circle cx=\"12\" cy=\"17\" r=\"0.8\" fill=\"currentColor\"/>",
    "thermometer": "<path d=\"M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4 4 0 1 0 5 0z\"/>",
    "droplet": "<path d=\"M12 2.5s6 7 6 11.5a6 6 0 0 1-12 0c0-4.5 6-11.5 6-11.5z\"/>",
    "door": "<path d=\"M6 21V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v17\"/><path d=\"M3 21h18\"/><circle cx=\"14\" cy=\"13\" r=\"0.8\" fill=\"currentColor\"/>",
    "motion": "<circle cx=\"13\" cy=\"4.5\" r=\"1.6\"/><path d=\"M11 8l-3 5 4 2-1 5\"/><path d=\"M14 11l4 1 2-3\"/><path d=\"M9 22l3-5\"/>",
    "water": "<path d=\"M2 18c1.5-1 3-1 4.5 0s3 1 4.5 0 3-1 4.5 0 3 1 4.5 0\"/><path d=\"M2 13c1.5-1 3-1 4.5 0s3 1 4.5 0 3-1 4.5 0 3 1 4.5 0\"/><path d=\"M12 3l3 5h-6z\"/>",
    "flame": "<path d=\"M8.5 14.5A2.5 2.5 0 0 0 11 17a7 7 0 0 0 7-7c0-1.5-.5-3-1.5-4-2 .5-3.5-.5-4-3-3 1-5 4-5 7 0 1.5.5 2.5 1 3.5z\"/>",
    "smarthome": "<path d=\"M3 11l9-8 9 8\"/><path d=\"M5 10.5V20h14v-9.5\"/><path d=\"M9.4 15.3a3.6 3.6 0 0 1 5.2 0\"/><path d=\"M11 17.3a1.6 1.6 0 0 1 2 0\"/><path d=\"M12 18.9h.01\"/>",
    "search": "<circle cx=\"11\" cy=\"11\" r=\"8\"/><line x1=\"21\" y1=\"21\" x2=\"16.65\" y2=\"16.65\"/>",
    "wifi": "<path d=\"M5 12.55a11 11 0 0 1 14 0M1.42 9a16 16 0 0 1 21.16 0M8.53 16.11a6 6 0 0 1 6.95 0\"/><line x1=\"12\" y1=\"20\" x2=\"12.01\" y2=\"20\"/>",
    "wifi-off": "<line x1=\"1\" y1=\"1\" x2=\"23\" y2=\"23\"/><path d=\"M16.72 11.06A11 11 0 0 1 19 12.55M5 12.55a10.94 10.94 0 0 1 5.17-2.39M10.71 5.05A16 16 0 0 1 22.58 9M1.42 9a15.9 15.9 0 0 1 4.7-2.88M8.53 16.11a6 6 0 0 1 6.95 0\"/><line x1=\"12\" y1=\"20\" x2=\"12.01\" y2=\"20\"/>",
    "battery": "<rect x=\"2\" y=\"7\" width=\"18\" height=\"10\" rx=\"2\"/><line x1=\"22\" y1=\"11\" x2=\"22\" y2=\"13\"/><line x1=\"6\" y1=\"11\" x2=\"6\" y2=\"13\"/>",
    "bolt": "<polygon points=\"13 2 3 14 12 14 11 22 21 10 12 10 13 2\"/>",
    "play": "<polygon points=\"6 4 20 12 6 20 6 4\"/>",
    "pause": "<rect x=\"6\" y=\"4\" width=\"4\" height=\"16\"/><rect x=\"14\" y=\"4\" width=\"4\" height=\"16\"/>",
    "globe": "<circle cx=\"12\" cy=\"12\" r=\"10\"/><line x1=\"2\" y1=\"12\" x2=\"22\" y2=\"12\"/><path d=\"M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20\"/>",
    "lock": "<rect x=\"3\" y=\"11\" width=\"18\" height=\"11\" rx=\"2\"/><path d=\"M7 11V7a5 5 0 0 1 10 0v4\"/>",
    "palette": "<circle cx=\"13.5\" cy=\"6.5\" r=\"1\"/><circle cx=\"17.5\" cy=\"10.5\" r=\"1\"/><circle cx=\"8.5\" cy=\"7.5\" r=\"1\"/><circle cx=\"6.5\" cy=\"12.5\" r=\"1\"/><path d=\"M12 2a10 10 0 1 0 0 20c1 0 1.6-.8 1.6-1.7 0-.4-.1-.8-.4-1.1a1.7 1.7 0 0 1 1.3-2.7H17a5 5 0 0 0 5-5A10 10 0 0 0 12 2z\"/>",
    "sparkles": "<path d=\"M12 3v4M12 17v4M3 12h4M17 12h4M5.6 5.6l2.8 2.8M15.6 15.6l2.8 2.8M5.6 18.4l2.8-2.8M15.6 8.4l2.8-2.8\"/>",
    "chevron-down": "<polyline points=\"6 9 12 15 18 9\"/>",
    "chevron-right": "<polyline points=\"9 6 15 12 9 18\"/>",
    "chevron-up": "<polyline points=\"6 15 12 9 18 15\"/>",
    "chevron-left": "<polyline points=\"15 6 9 12 15 18\"/>",
    "grip-resize": "<polyline points=\"22 14 14 22\"/><polyline points=\"22 8 8 22\"/>",
    "menu": "<line x1=\"3\" y1=\"6\" x2=\"21\" y2=\"6\"/><line x1=\"3\" y1=\"12\" x2=\"21\" y2=\"12\"/><line x1=\"3\" y1=\"18\" x2=\"21\" y2=\"18\"/>",
    "alert": "<path d=\"M10.3 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.41 0z\"/><line x1=\"12\" y1=\"9\" x2=\"12\" y2=\"13\"/><line x1=\"12\" y1=\"17\" x2=\"12.01\" y2=\"17\"/>",
    "info": "<circle cx=\"12\" cy=\"12\" r=\"10\"/><line x1=\"12\" y1=\"16\" x2=\"12\" y2=\"12\"/><line x1=\"12\" y1=\"8\" x2=\"12.01\" y2=\"8\"/>",
    "copy": "<rect x=\"9\" y=\"9\" width=\"13\" height=\"13\" rx=\"2\" ry=\"2\"/><path d=\"M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1\"/>",
    "power": "<path d=\"M18.36 6.64a9 9 0 1 1-12.73 0\"/><line x1=\"12\" y1=\"2\" x2=\"12\" y2=\"12\"/>",
    "chart": "<path d=\"M3 3v18h18\"/><polyline points=\"7 15 11 10 14 13 20 6\"/>",
    "layers": "<polygon points=\"12 2 2 7 12 12 22 7 12 2\"/><polyline points=\"2 17 12 22 22 17\"/><polyline points=\"2 12 12 17 22 12\"/>",
}


def icon(name: str, size: int = 20, cls: str = "", stroke_width: float = 1.8) -> Markup:
    """Inline SVG markup for `name` (empty for an unknown icon)."""
    inner = ICONS.get(name)
    if inner is None:
        return Markup("")
    return Markup(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
        f'stroke-width="{stroke_width}" stroke-linecap="round" stroke-linejoin="round" width="{int(size)}" '
        f'height="{int(size)}" class="{Markup.escape(cls)}" aria-hidden="true">{inner}</svg>'
    )
