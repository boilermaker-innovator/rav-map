#!/usr/bin/env python3
"""Refresh the Main Roads WA data embedded in index.html.

Usage, from the repo root:   python3 tools/refresh-data.py
Needs only Python 3. The website itself has no build step; this is a helper.

For each vehicle class it downloads the "With Conditions" and "Without
Conditions" GeoJSON layers from the Main Roads WA Open Data portal, then:
  - keeps only the fields the map uses
  - drops points that move the line by less than TOLERANCE_M metres
  - rounds coordinates to 5 decimals (about 1 m)
and rewrites the block between the RAV-DATA markers in index.html.
"""
import datetime, html, json, math, os, re, time, urllib.request

TOLERANCE_M = 3
# class -> (ArcGIS item id, layer number): with conditions, without conditions
SOURCES = {
    "27.5": [("b0d3157783c548b6bad88d84b2c0bab0", 695), ("2ddc73c008c34a8ebaae2c11ac4eac50", 696)],
    "36.5": [("5e4de9bfa6c1482c85a17950f06c7ab8", 700), ("6c3282c8b3604362aa64f1ec579707b1", 701)],
    "53.5": [("2a36faf370954d65965db64d02a879ab", 705), ("acdfe3abfcb3440a981e5923d985a016", 706)],
}
URL = "https://hub.arcgis.com/api/download/v1/items/%s/geojson?layers=%d"
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "index.html")


def download(item, layer):
    # The portal may answer with a "still preparing" message first, so retry.
    for attempt in range(10):
        with urllib.request.urlopen(URL % (item, layer), timeout=120) as r:
            data = json.load(r)
        if data.get("type") == "FeatureCollection" and data["features"]:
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
    return [[round(points[i][0], 5), round(points[i][1], 5)] for i in sorted(keep)]


def conditions(raw):
    """Turn the portal's HTML list into plain-text items."""
    items = re.split(r"</?li[^>]*>", raw or "")
    items = [html.unescape(re.sub(r"<[^>]+>", "", i)) for i in items]
    return [" ".join(i.split()) for i in items if i.strip()]


def convert(feature, restricted):
    p, g = feature["properties"], feature["geometry"]
    props = {k: p[k] for k in ("ROAD_NAME", "START_SLK", "END_SLK")}
    if restricted:
        props["CONDITIONS"] = conditions(p.get("CONDITION")) or ["Conditions apply - see Main Roads WA"]
    if g["type"] == "LineString":
        coords = simplify(g["coordinates"])
    elif g["type"] == "MultiLineString":
        coords = [simplify(line) for line in g["coordinates"]]
    else:
        raise SystemExit("Unexpected geometry: " + g["type"])
    return {"type": "Feature", "properties": props, "geometry": {"type": g["type"], "coordinates": coords}}


def main():
    lines = []
    for name, (restricted, general) in SOURCES.items():
        # General access first, so restricted sections draw on top.
        features = [convert(f, False) for f in download(*general) if f["geometry"]]
        features += [convert(f, True) for f in download(*restricted) if f["geometry"]]
        text = json.dumps({"type": "FeatureCollection", "features": features},
                          separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
        lines.append('RAV_DATA["%s"] = %s;' % (name, text))
        print("%sm: %d sections, %.2f MB" % (name, len(features), len(text.encode()) / 1e6))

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
