#!/usr/bin/env python3
"""Refresh the Main Roads WA data embedded in index.html.

Usage, from the repo root:   python3 tools/refresh-data.py
Needs only Python 3. The website itself has no build step; this is a helper.

For each network it downloads the "With Conditions" and "Without
Conditions" GeoJSON layers from the Main Roads WA Open Data portal, then:
  - keeps only the fields the map uses
  - drops points that move the line by less than TOLERANCE_M metres
  - rounds coordinates to 5 decimals (about 1 m) and encodes them compactly
  - joins road ends to the road they meet, and keeps every junction point exactly,
    so the page can build a routable network
  - adds the turn bans and banned bridges, and marks sections a route may not use
and rewrites the block between the RAV-DATA markers in index.html.
"""
import collections, datetime, difflib, html, json, math, os, re, sys, time, urllib.request

TOLERANCE_M = 3
# Road ends this close to another road are treated as meeting it. Main Roads'
# lines nearly always share exact points, so this stays small: a larger value
# would invent links between roads that do not connect.
JOIN_M = 10
# RAV_DATA key -> network name, vehicle length in metres, then (ArcGIS item id,
# layer number) for its layers. Network names are checked against the download,
# so a wrong id cannot silently put the wrong network on the map.
SOURCES = {
    "2": ("Tandem Drive Network 2", 27.5, {
        "COND": ("65783aebb0c4475ba3505d82963e66c4", 36), "GEN": ("84224c8f1499489b98e2d7e61269a96e", 37),
        "intersections": ("7ffdf5085ca84a388f638f91385e4824", 35), "bridges": ("9aaaabe7d0584145810d60566cfcbae5", 34)}),
    "6": ("Tandem Drive Network 6", 36.5, {
        "COND": ("8e7b022d2239473a9a469087b1fd5060", 56), "GEN": ("8a95a27360764d1da173fa972c480b40", 57),
        "intersections": ("1f7ca43f96144d8996f8ad83f3f55fcd", 55), "bridges": ("91ecd6b31df341e8b36ce50b24e6e7ad", 54)}),
    # Main Roads publishes no bridge bans for Network 10.
    "10": ("Tandem Drive Network 10", 53.5, {
        "COND": ("1b46c5348f1b47529521fc4d69190553", 76), "GEN": ("b2aec0f0120143f48ca37ebb0ee81953", 77),
        "intersections": ("26a6cf84545a48d1a34b293628e03429", 75)}),
}

# Road train assembly areas: (ArcGIS item id, layer number)
RTA_SOURCE = ("101ed41adefc4356a3122c0f79170d8b", 0)

# Conditions that close a section to the vehicle on the button. Never routed on.
CLOSED = {
    "2": r"prohibited for a category 2 b.double|for a rav category 2 - b double|exceeding \(?2[0-7](\.\d)? ?m.*not permitted|25m car carrier",
    "6": r"$^",
    "10": r"$^",
}
CLOSED_ALL = r"railway crossing.*not (to be|permitted to be) crossed|rail crossing.*not to be crossed|crossing .*not permitted to be crossed"
# Conditions that limit who may use a section, or which way or how far. A route
# may start or finish on these but never pass through.
LIMITED = (r"must not be used as a through route|agricultural products and inputs only|empty travel only|field days only"
           r"|clockwise direction only|westerly direction only|east ?bound|^(access|entry|acess|delivery|deliveries|operations? permitted|permitted) .*\bonly\b"
           r"|entrance only|^no access|no access (permitted )?(to|via)\b")

URL = "https://hub.arcgis.com/api/download/v1/items/%s/geojson?layers=%d"
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "index.html")


def fetch(item, layer):
    # The portal may answer with a "still preparing" message first, so retry.
    for attempt in range(10):
        with urllib.request.urlopen(URL % (item, layer), timeout=120) as r:
            data = json.load(r)
        if data.get("type") == "FeatureCollection" and data["features"]:
            return data["features"]
        time.sleep(6)
    raise SystemExit("Main Roads WA did not return layer %d. index.html was not changed." % layer)


def download(network, kind, item, layer):
    features = fetch(item, layer)
    found = {f["properties"]["NETWORK"] for f in features}
    if kind in ("COND", "GEN"):
        found |= {f["properties"]["ACCESS_TYPE"] for f in features} ^ {kind}
    if found != {network}:
        raise SystemExit("Layer %d is %s, expected %s %s. Nothing changed." % (layer, found, network, kind))
    return features


def assembly_areas():
    """Road train assembly areas as GeoJSON points."""
    out = []
    for f in fetch(*RTA_SOURCE):
        p = f["properties"]
        if p["RTAA"] != "Yes":  # the layer also holds the odd plain truck bay
            continue
        name = re.sub(r"\s*(road train assembly area|rtaa)\s*$", "", p["IIT_DESC"], flags=re.I).title()
        out.append({"type": "Feature", "properties": {"NAME": name}, "geometry": {
            "type": "Point", "coordinates": [round(x, 5) for x in f["geometry"]["coordinates"][:2]]}})
    print("Road train assembly areas: %d" % len(out))
    return {"type": "FeatureCollection", "features": sorted(out, key=lambda f: f["properties"]["NAME"])}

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
    """Encoded polyline format. Points are (lon, lat) in whole 1/100000 degrees."""
    out, last = [], (0, 0)
    for lon, lat in points:
        for a, b in zip((lat, lon), last):
            v = (a - b) << 1
            v = ~v if v < 0 else v
            while v >= 32:
                out.append(chr((32 | (v & 31)) + 63))
                v >>= 5
            out.append(chr(v + 63))
        last = (lat, lon)
    return "".join(out)


def grid_point(lonlat):
    return (round(lonlat[0] * 1e5), round(lonlat[1] * 1e5))


def project(p, a, b):
    """Nearest point to p on segment a-b, as (metres away, share of the way along)."""
    kx, ky = 1.1132 * math.cos(math.radians(p[1] / 1e5)), 1.10574
    ax, ay, bx, by = (a[0] - p[0]) * kx, (a[1] - p[1]) * ky, (b[0] - p[0]) * kx, (b[1] - p[1]) * ky
    dx, dy = bx - ax, by - ay
    q = dx * dx + dy * dy
    t = max(0, min(1, -(ax * dx + ay * dy) / q)) if q else 0
    return math.hypot(ax + t * dx, ay + t * dy), t


class Lines:
    """All lines of a network, with a lookup of which segments are near a point."""
    CELL = 200  # 1/100000 degrees, about 200 m

    def __init__(self, lines):
        self.lines = lines  # lists of grid points
        self.cells = collections.defaultdict(list)
        self.extra = collections.defaultdict(list)  # (line, segment) -> [(share, point)]
        for j, pts in enumerate(lines):
            for i, (a, b) in enumerate(zip(pts, pts[1:])):
                for x in range(min(a[0], b[0]) // self.CELL, max(a[0], b[0]) // self.CELL + 1):
                    for y in range(min(a[1], b[1]) // self.CELL, max(a[1], b[1]) // self.CELL + 1):
                        self.cells[x, y].append((j, i, a, b))

    def nearest(self, p, limit, skip=None):
        best = (limit, None)
        cx, cy = p[0] // self.CELL, p[1] // self.CELL
        for x in (cx - 1, cx, cx + 1):
            for y in (cy - 1, cy, cy + 1):
                for j, i, a, b in self.cells.get((x, y), ()):
                    if j != skip:
                        d, t = project(p, a, b)
                        if d < best[0]:
                            best = (d, (j, i, a, b, t))
        return best[1]

    def attach(self, hit):
        """Make the hit a real point of its line, and return that point."""
        j, i, a, b, t = hit
        q = (round(a[0] + t * (b[0] - a[0])), round(a[1] + t * (b[1] - a[1])))
        if q not in (a, b):
            self.extra[j, i].append((t, q))
        return q

    def finish(self):
        for (j, i) in sorted(self.extra, reverse=True):
            self.lines[j][i + 1:i + 1] = [q for _, q in sorted(set(self.extra[j, i]))]


ABBREV = {"highway": "hwy", "road": "rd", "street": "st", "avenue": "av", "ave": "av", "drive": "dr", "drv": "dr",
          "freeway": "fwy", "terrace": "tce", "crescent": "cr", "cres": "cr", "court": "ct", "place": "pl",
          "boulevard": "bvd", "lane": "ln", "track": "trk", "mount": "mt", "way": "wy", "bypass": "bypa"}


def norm(name):
    words = re.sub(r"['.]", "", name.lower())
    return " ".join(ABBREV.get(w, w) for w in re.split(r"[^a-z0-9]+", words) if w)


def match_road(text, names):
    """Which of the roads at this junction does the text mean?"""
    want = norm(re.sub(r"\b\d{7}\b", "", text))
    for n in names:
        if norm(n) == want:
            return n
    close = difflib.get_close_matches(want, [norm(n) for n in names], 1, 0.75)
    for n in names:
        if close and norm(n) == close[0]:
            return n
    return None


INTO = r"(?:in ?to|on ?to|unto|to)"
TURN_RULES = [
    re.compile(r"^no (?P<turn>left|right)(?: hand)? turns?(?: is| are)?(?: permitted)? %s (?P<into>.+?)(?: from (?P<from>.+?))?(?: permitted)?$" % INTO, re.I),
    re.compile(r"^no (?P<turn>left|right)(?: hand)? turns?(?: is| are)?(?: permitted)? from (?P<from>.+?) %s (?P<into>.+?)(?: permitted)?$" % INTO, re.I),
    re.compile(r"^(?P<only>left|right) turn only(?: is)?(?: permitted)? %s (?P<into>.+?) from (?P<from>.+)$" % INTO, re.I),
    re.compile(r"^no (?:access|entry|exit|entry or exit)(?: is)?(?: permitted| permit)? from (?P<from>.+?) %s (?P<into>.+)$" % INTO, re.I),
    re.compile(r"^no (?:access|entry|exit|entry or exit)(?: is)?(?: permitted| permit)? %s (?P<into>.+?)(?: from (?P<from>.+?))?$" % INTO, re.I),
]
TOO_LONG = re.compile(r"^combinations exceeding (?P<m>[\d.]+) ?m\w*(?: in length)?[ ,-]+(?P<rule>no access.*)$", re.I)
NO_CROSSING = re.compile(r"^combinations exceeding (?P<m>[\d.]+) ?m.* (?:must not|not to) cross\b", re.I)
TO_OR_FROM = re.compile(r"^no access(?: is)?(?: permitted)? to (?:or|and|&) from (?P<road>.+)$", re.I)


def parse_turn_rules(text, names, length):
    """Turn a rule like "No right turn permitted into A Rd from B Rd." into bans
    (kind, into, from): L/R = that turn, A = any way, X = no passing at all,
    None = any road.
    Returns None if any part is not understood."""
    bans = []
    text = " ".join(re.sub(r"\([^)]*\)", " ", text).split())
    for part in re.split(r"\.\s+(?=No |Left |Right )|;\s*", text):
        part = part.strip(" .")
        crossing = NO_CROSSING.match(part)
        if crossing:
            bans += [("X", None, None)] if length > float(crossing["m"]) else []
            continue
        long = TOO_LONG.match(part)
        if long:
            if length <= float(long["m"]):
                continue
            part = long["rule"]
        both = TO_OR_FROM.match(part)
        if both:
            road = match_road(both["road"], names)
            if not road:
                return None
            bans += [("A", road, None), ("A", None, road)]
            continue
        rule = next((m for m in (x.match(part) for x in TURN_RULES) if m), None)
        if not rule:
            return None
        g = rule.groupdict()
        into = match_road(g["into"], names)
        origin = match_road(g["from"], names) if g["from"] else None
        if not into or (g["from"] and not origin):
            return None
        kind = {"left": "L", "right": "R"}.get((g.get("turn") or "").lower(), "A")
        if g.get("only"):
            kind = "R" if g["only"].lower() == "left" else "L"
        bans.append((kind, into, origin))
    return bans


def conditions(raw):
    """Turn the portal's HTML list into plain-text items."""
    items = re.split(r"</?li[^>]*>", raw or "")
    items = [html.unescape(re.sub(r"<[^>]+>", "", i)) for i in items]
    return [" ".join(i.split()) for i in items if i.strip()]


def compact(key, length, layers):
    """Build the block for one network. Names and conditions repeat a lot, so each
    is stored once and referred to by index."""
    names, conds, sections, owner, lines = {}, {}, [], [], []
    # General access first, so restricted sections draw on top.
    for kind in ("GEN", "COND"):
        for f in layers[kind]:
            p, g = f["properties"], f["geometry"]
            if not g:
                continue
            if g["type"] not in ("LineString", "MultiLineString"):
                raise SystemExit("Unexpected geometry: " + g["type"])
            c = -1
            if kind == "COND":
                text = tuple(conditions(p.get("CONDITION"))) or ("Conditions apply - see Main Roads WA",)
                c = conds.setdefault(text, len(conds))
            sections.append([names.setdefault(p["ROAD_NAME"], len(names)), p["START_SLK"], p["END_SLK"], c])
            for line in [g["coordinates"]] if g["type"] == "LineString" else g["coordinates"]:
                pts = [grid_point(x) for x in line]
                pts = [x for i, x in enumerate(pts) if i == 0 or x != pts[i - 1]]
                if len(pts) > 1:
                    lines.append(pts)
                    owner.append(len(sections) - 1)
    road_names = list(names)

    # Join road ends to the road they meet.
    users = collections.defaultdict(set)
    for j, pts in enumerate(lines):
        for x in pts:
            users[x].add(j)
    net, joined = Lines(lines), 0
    for j, pts in enumerate(lines):
        for end in (0, -1):
            if len(users[pts[end]]) > 1:
                continue
            hit = net.nearest(pts[end], JOIN_M, skip=j)
            if hit:
                q = net.attach(hit)
                users[q] |= {j, hit[0]}
                pts[end] = q
                joined += 1

    # Bridges that must not be crossed become a point no route may pass.
    bans, unread = [], []
    for f in layers.get("bridges", []):
        if "not to be crossed" not in f["properties"]["CONDITION"].lower():
            raise SystemExit("New kind of bridge rule: " + f["properties"]["CONDITION"])
        hit = net.nearest(grid_point(f["geometry"]["coordinates"]), 60)
        if not hit:
            raise SystemExit("Bridge not on the network: %s" % f["properties"]["ROAD_NAME"])
        bans.append([*net.attach(hit), "X", -1, -1])
    net.finish()

    users = collections.defaultdict(list)
    for j, pts in enumerate(lines):
        for x in pts:
            users[x].append(j)
    junctions = {x for x, js in users.items() if len(js) > 1} | {x for pts in lines for x in (pts[0], pts[-1])}

    # Turn bans, each pinned to its junction.
    nearby = collections.defaultdict(list)
    for x in junctions:
        nearby[x[0] // 100, x[1] // 100].append(x)
    for f in layers["intersections"]:
        text, at = " ".join((f["properties"]["CONDITION"] or "").split()), grid_point(f["geometry"]["coordinates"])
        near = [x for a in (-1, 0, 1) for b in (-1, 0, 1) for x in nearby[at[0] // 100 + a, at[1] // 100 + b]]
        near = min(near, key=lambda x: project(at, x, x)[0], default=None)
        if not near or project(at, near, near)[0] > 50:
            unread.append("(not on the network) " + text)
            continue
        here = {road_names[sections[owner[j]][0]] for j in users[near]}
        rules = parse_turn_rules(text, sorted(here), length)
        if rules is None:
            unread.append(text)
            bans.append([*near, "?", text, f["properties"]["NODE_DESCR"] or ""])
        else:
            bans += [[*near, k, names[i] if i else -1, names[o] if o else -1] for k, i, o in rules]

    # Simplify between junctions only, so junction points stay exact.
    keep = junctions | {(b[0], b[1]) for b in bans}
    for j, pts in enumerate(lines):
        out, start = [pts[0]], 0
        for i in range(1, len(pts)):
            if pts[i] in keep or i == len(pts) - 1:
                piece = simplify([(x / 1e5, y / 1e5) for x, y in pts[start:i + 1]])
                out += [grid_point(x) for x in piece[1:]]
                start = i
        sections[owner[j]].append(encode(out))

    def having(pattern):
        return [i for c, i in conds.items() if any(re.search(pattern, t, re.I) for t in c)]
    closed = having(CLOSED[key] + "|" + CLOSED_ALL)
    print("  %d road ends joined, %d turn and bridge bans, %d rules not understood (shown as warnings)"
          % (joined, sum(b[2] != "?" for b in bans), len(unread)))
    for t in unread if "-v" in sys.argv else []:
        print("    ?", t)
    return {"names": road_names, "conditions": list(conds), "sections": sections, "bans": bans,
            "closed": closed, "limited": [i for i in having(LIMITED) if i not in closed]}


def main():
    lines = []
    for key, (network, length, layers) in SOURCES.items():
        data = compact(key, length, {kind: download(network, kind, *ids) for kind, ids in layers.items()})
        text = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
        lines.append('RAV_DATA["%s"] = %s;' % (key, text))
        print("%s: %d sections, %.2f MB" % (network, len(data["sections"]), len(text.encode()) / 1e6))

    lines.append("const RTA_DATA = %s;" % json.dumps(assembly_areas(), separators=(",", ":")).replace("</", "<\\/"))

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
