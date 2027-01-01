#!/usr/bin/env python3
"""Refresh the Main Roads WA data embedded in index.html.

Usage, from the repo root:   python3 tools/refresh-data.py
Needs only Python 3. The website itself has no build step; this is a helper.

For each network it downloads the "With Conditions" and "Without
Conditions" GeoJSON layers from the Main Roads WA Open Data portal, then:
  - keeps only the fields the map uses
  - drops points that move the line by less than TOLERANCE_M metres
  - rounds coordinates to 5 decimals (about 1 m) and encodes them compactly
and rewrites the block between the RAV-DATA markers in index.html.
"""
import datetime, html, json, math, os, re, time, urllib.request

TOLERANCE_M = 3
# RAV_DATA key -> network name, then (ArcGIS item id, layer number) for the
# "With Conditions" and "Without Conditions" halves. The name is checked against
# the download, so a wrong id cannot silently put the wrong network on the map.
SOURCES = {
    "2": ("Tandem Drive Network 2", ("65783aebb0c4475ba3505d82963e66c4", 36), ("84224c8f1499489b98e2d7e61269a96e", 37)),
    "36.5": ("36.5m Oversize Road Train Network", ("5e4de9bfa6c1482c85a17950f06c7ab8", 700), ("6c3282c8b3604362aa64f1ec579707b1", 701)),
    "53.5": ("53.5m Oversize Road Train Network", ("2a36faf370954d65965db64d02a879ab", 705), ("acdfe3abfcb3440a981e5923d985a016", 706)),
}
URL = "https://hub.arcgis.com/api/download/v1/items/%s/geojson?layers=%d"
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "index.html")


def download(network, access, item, layer):
    # The portal may answer with a "still preparing" message first, so retry.
    for attempt in range(10):
        with urllib.request.urlopen(URL % (item, layer), timeout=120) as r:
            data = json.load(r)
        if data.get("type") == "FeatureCollection" and data["features"]:
            found = {(f["properties"]["NETWORK"], f["properties"]["ACCESS_TYPE"]) for f in data["features"]}
            if found != {(network, access)}:
                raise SystemExit("Layer %d is %s, expected %s %s. Nothing changed." % (layer, found, network, access))
            return data["features"]
        time.sleep(6)
    raise SystemExit("Main Roads WA did not return layer %d. index.html was not changed." % layer)


def simplify(points):
    """Douglas-Peucker, measured in metres."""
    kx = 111320 * math.cos(math.radians(points[0][1]))
    xy = [(p[0] * kx, p[1] * 110574) for p in points]
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = xy[a], xy[b]
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        far, index = TOLERANCE_M ** 2, None
        for i in range(a + 1, b):
            px, py = xy[i][0] - ax, xy[i][1] - ay
            t = max(0, min(1, (px * dx + py * dy) / length2)) if length2 else 0
            d = (px - t * dx) ** 2 + (py - t * dy) ** 2
            if d > far:
                far, index = d, i
        if index is not None:
            keep.add(index)
            stack += [(a, index), (index, b)]
    return [points[i] for i in sorted(keep)]


def encode(points):
    """Encoded polyline format, 5 decimals."""
    out, last = [], (0, 0)
    for lon, lat, *_ in points:
        here = (round(lat * 1e5), round(lon * 1e5))
        for a, b in zip(here, last):
            v = (a - b) << 1
            v = ~v if v < 0 else v
            while v >= 32:
                out.append(chr((32 | (v & 31)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        last = here
    return "".join(out)


def conditions(raw):
    """Turn the portal's HTML list into plain-text items."""
    items = re.split(r"</?li[^>]*>", raw or "")
    items = [html.unescape(re.sub(r"<[^>]+>", "", i)) for i in items]
    return [" ".join(i.split()) for i in items if i.strip()]


def compact(restricted, general):
    """Names and conditions repeat a lot, so store each once and refer to it by index."""
    names, conds, sections = {}, {}, []
    # General access first, so restricted sections draw on top.
    for is_restricted, features in ((False, general), (True, restricted)):
        for f in features:
            p, g = f["properties"], f["geometry"]
            if not g:
                continue
            if g["type"] not in ("LineString", "MultiLineString"):
                raise SystemExit("Unexpected geometry: " + g["type"])
            lines = [g["coordinates"]] if g["type"] == "LineString" else g["coordinates"]
            c = -1
            if is_restricted:
                text = tuple(conditions(p.get("CONDITION"))) or ("Conditions apply - see Main Roads WA",)
                c = conds.setdefault(text, len(conds))
            name = names.setdefault(p["ROAD_NAME"], len(names))
            sections.append([name, p["START_SLK"], p["END_SLK"], c] + [encode(simplify(l)) for l in lines])
    return {"names": list(names), "conditions": list(conds), "sections": sections}


def main():
    lines = []
    for key, (network, restricted, general) in SOURCES.items():
        data = compact(download(network, "COND", *restricted), download(network, "GEN", *general))
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
        lines.append('RAV_DATA["%s"] = %s;' % (key, text))
        print("%s: %d sections, %.2f MB" % (network, len(data["sections"]), len(text.encode()) / 1e6))

    # Perth date, whatever machine this runs on.
    perth = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    block = 'const DATA_DATE = "%s";\nconst RAV_DATA = {};\n%s\n' % (perth.date(), "\n".join(lines))
    with open(PAGE, encoding="utf-8") as f:
        page = f.read()
    page, n = re.subn(r"(// RAV-DATA-START\n).*?(// RAV-DATA-END)",
                      lambda m: m.group(1) + block + m.group(2), page, flags=re.S)
    if n != 1:
        raise SystemExit("RAV-DATA markers not found in index.html. Nothing changed.")
    with open(PAGE, "w", encoding="utf-8") as f:
        f.write(page)
    print("index.html is now %.2f MB" % (len(page.encode()) / 1e6))


if __name__ == "__main__":
    main()
