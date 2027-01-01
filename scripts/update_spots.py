#!/usr/bin/env python3
"""
Daily updater & auditor for Hong Kong motorcycle parking spaces (電單車骨位).
1. Downloads official Transport Department ON_STREET_PARK.csv + ON_STREET_PARK_PT.kmz.
2. Clusters bays with tight 12m gap threshold + max 28m cluster radius splitting so separate
   roadside bone-space rows (e.g. Cheung Sha Wan Sports Centre entrance 3 bays vs opposite 39 bays)
   are NEVER merged into a single distant pin.
3. Enriches unnamed clusters via HK GeoInfo Map (/identify).
4. Optionally supplements verified public OpenStreetMap amenity=motorcycle_parking sites >40m
   from any official TD bay (excluding private/customer-only lots; preserves prior OSM entries if
   Overpass is temporarily unreachable).
5. Runs strict integrity assertions (zero lost TD bays, max offset <= 28m, valid HK coords) before
   writing spots.json, status.json, changelog.json, and bumping sw.js.
"""
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import ssl
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV_URL = "https://static.data.gov.hk/td/road-network-v2/ON_STREET_PARK.csv"
KMZ_URL = "https://static.data.gov.hk/td/road-network-v2/ON_STREET_PARK_PT.kmz"
OVERPASS_ENDPOINTS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

SPOTS_PATH = os.path.join(ROOT, "spots.json")
STATUS_PATH = os.path.join(ROOT, "status.json")
CHANGELOG_PATH = os.path.join(ROOT, "changelog.json")
SW_PATH = os.path.join(ROOT, "sw.js")

HKT = dt.timezone(dt.timedelta(hours=8))
GAP_CLUSTER_M = 12.0
MAX_CLUSTER_RADIUS_M = 28.0
OSM_MIN_DIST_FROM_TD_M = 40.0
OSM_DEDUP_M = 20.0
SSL_CTX = ssl.create_default_context()


def fetch_bytes(url: str, data: bytes = None, timeout: int = 60) -> bytes:
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": "HKMotoParkingUpdater/2.0",
            "Accept-Encoding": "gzip, identity",
        },
    )
    with urllib.request.urlopen(req, context=SSL_CTX, timeout=timeout) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip" or raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw


def dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def in_hk(lat: float, lon: float) -> bool:
    return 22.15 <= lat <= 22.56 and 113.82 <= lon <= 114.45


def wgs84_to_hk80_approx(lat: float, lon: float):
    """Good within ~15m across urban HK for GeoInfo reverse street-name lookup."""
    x = 833857.0 + (lon - 114.15548) * 103050.0
    y = 822100.0 + (lat - 22.33852) * 110760.0
    return x, y


def lookup_street_name(x: float, y: float):
    if not x or not y:
        return "", ""
    url = f"https://www.map.gov.hk/gs/api/v1.0.0/identify?x={x:.1f}&y={y:.1f}&lang=zh"
    try:
        raw = fetch_bytes(url, timeout=10)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        # Prefer road/street names over building names
        candidates = []
        for res in data.get("results", []):
            if res.get("type") != "ADDRESS":
                continue
            for info in res.get("addressInfo", []) or []:
                cn = (info.get("cname") or "").strip()
                en = (info.get("ename") or "").strip().title()
                if cn or en:
                    candidates.append((cn, en))
        for cn, en in candidates:
            if cn and re.search(r"[街道路里巷徑坊坪村灣邨道橋]$", cn):
                return cn, en or cn
        if candidates:
            cn, en = candidates[0]
            return cn or en, en or cn
    except Exception:
        pass
    return "", ""


def split_oversized_component(comp):
    """Recursively split a cluster along its widest axis until every bay is <= MAX_CLUSTER_RADIUS_M from centroid."""
    total_cap = sum(p[2] for p in comp)
    avg_lat = sum(p[0] * p[2] for p in comp) / total_cap
    avg_lon = sum(p[1] * p[2] for p in comp) / total_cap
    max_r = max(dist_m(avg_lat, avg_lon, p[0], p[1]) for p in comp)
    if max_r <= MAX_CLUSTER_RADIUS_M or len(comp) <= 1:
        return [comp]

    # Split along the axis with larger metric span
    cos_lat = math.cos(math.radians(avg_lat))
    lat_span = (max(p[0] for p in comp) - min(p[0] for p in comp)) * 111320.0
    lon_span = (max(p[1] for p in comp) - min(p[1] for p in comp)) * 111320.0 * cos_lat
    if lat_span >= lon_span:
        ordered = sorted(comp, key=lambda p: (p[0], p[1]))
    else:
        ordered = sorted(comp, key=lambda p: (p[1], p[0]))

    mid = len(ordered) // 2
    left, right = ordered[:mid], ordered[mid:]
    if not left or not right:
        return [comp]
    return split_oversized_component(left) + split_oversized_component(right)


def fetch_osm_supplement(raw_td_pts, prev_osm_spots):
    """Fetch public OSM motorcycle_parking spots >40m from any raw TD bay."""
    # Spatial grid for fast TD proximity lookup
    grid = defaultdict(list)
    for la, lo in raw_td_pts:
        grid[(int(la * 1000), int(lo * 1000))].append((la, lo))

    def min_td_dist(la, lo):
        gx, gy = int(la * 1000), int(lo * 1000)
        best = 999999.0
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for tla, tlo in grid.get((gx + dx, gy + dy), ()):
                    d = dist_m(la, lo, tla, tlo)
                    if d < best:
                        best = d
        return best

    query = """
[out:json][timeout:30];
(
  node["amenity"="motorcycle_parking"](22.15,113.82,22.56,114.45);
  way["amenity"="motorcycle_parking"](22.15,113.82,22.56,114.45);
);
out center tags;
"""
    elements = None
    for ep in OVERPASS_ENDPOINTS:
        try:
            raw = fetch_bytes(ep, data=urllib.parse.urlencode({"data": query}).encode("utf-8"), timeout=35)
            elements = json.loads(raw.decode("utf-8")).get("elements", [])
            print(f"Fetched {len(elements)} OSM motorcycle_parking elements from {ep}")
            break
        except Exception as e:
            print(f"OSM endpoint failed ({ep}): {e}")

    if elements is None:
        print("Overpass unavailable; preserving previous OSM supplemental spots.")
        return prev_osm_spots, False

    raw_candidates = []
    for e in elements:
        tags = e.get("tags", {}) or {}
        access = (tags.get("access") or "").strip().lower()
        if access in ("private", "no", "customers", "permit", "residents"):
            continue
        la = e.get("lat") if e.get("lat") is not None else (e.get("center") or {}).get("lat")
        lo = e.get("lon") if e.get("lon") is not None else (e.get("center") or {}).get("lon")
        if la is None or lo is None or not in_hk(la, lo):
            continue
        if min_td_dist(la, lo) <= OSM_MIN_DIST_FROM_TD_M:
            continue
        cap_raw = (tags.get("capacity") or "").strip()
        cap = int(cap_raw) if cap_raw.isdigit() and 1 <= int(cap_raw) <= 500 else 0
        name_zh = (tags.get("name:zh-Hant") or tags.get("name:zh") or "").strip()
        name_en = (tags.get("name:en") or "").strip()
        raw_name = (tags.get("name") or "").strip()
        if not name_zh and raw_name and re.search(r"[\u4e00-\u9fff]", raw_name):
            name_zh = raw_name
        if not name_en and raw_name and not re.search(r"[\u4e00-\u9fff]", raw_name):
            name_en = raw_name
        rem_parts = []
        if tags.get("fee") == "yes":
            rem_parts.append("收費")
        elif tags.get("fee") == "no":
            rem_parts.append("免費")
        if tags.get("covered") == "yes":
            rem_parts.append("有蓋")
        if tags.get("maxstay"):
            rem_parts.append(f"限泊 {tags['maxstay']}")
        raw_candidates.append({
            "lat": round(float(la), 6),
            "lon": round(float(lo), 6),
            "chi": name_zh,
            "eng": name_en,
            "cap": cap,
            "rem": " · ".join(rem_parts),
        })

    # Deduplicate OSM points within 20m (keep higher capacity / named entry)
    raw_candidates.sort(key=lambda c: (-c["cap"], -len(c["chi"])))
    kept = []
    for c in raw_candidates:
        if any(dist_m(c["lat"], c["lon"], k["lat"], k["lon"]) <= OSM_DEDUP_M for k in kept):
            continue
        kept.append(c)

    # Enrich unnamed OSM spots via GeoInfo Map (reusing prev_osm_spots names when within 25m)
    for c in kept:
        if not c["chi"]:
            for ps in prev_osm_spots:
                if ps[2] and ps[2] != "社區電單車位" and dist_m(c["lat"], c["lon"], ps[0], ps[1]) <= 25.0:
                    c["chi"], c["eng"] = ps[2], ps[3]
                    break
        if not c["chi"]:
            x, y = wgs84_to_hk80_approx(c["lat"], c["lon"])
            cn, en = lookup_street_name(x, y)
            c["chi"] = cn or "社區電單車位"
            c["eng"] = en or "Public Motorcycle Parking (OSM)"

    osm_spots = []
    for c in sorted(kept, key=lambda k: (k["chi"], k["lat"], k["lon"])):
        osm_spots.append([c["lat"], c["lon"], c["chi"], c["eng"], c["cap"], c["rem"], "osm"])
    return osm_spots, True


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def spot_signature(spot_list):
    """Map rounded coordinate+name+source key -> capacity for readable diffing."""
    m = {}
    for s in spot_list:
        src = s[6] if len(s) >= 7 else "td"
        key = (round(s[0], 4), round(s[1], 4), s[2], src)
        m[key] = m.get(key, 0) + int(s[4])
    return m


def main():
    now_hkt = dt.datetime.now(HKT)
    today_str = now_hkt.strftime("%Y-%m-%d")
    ts_compact = now_hkt.strftime("%Y%m%d%H%M")

    prev_data = load_json(SPOTS_PATH, {"updated": today_str, "totalBays": 0, "spots": []})
    prev_spots = prev_data.get("spots", [])
    prev_named = [s for s in prev_spots if s[2] and s[2] not in ("路旁電單車位", "社區電單車位") and (len(s) < 7 or s[6] != "osm")]
    prev_osm = [s for s in prev_spots if len(s) >= 7 and s[6] == "osm"]
    changelog = load_json(CHANGELOG_PATH, [])

    print("Downloading official TD CSV & KMZ...")
    csv_bytes = fetch_bytes(CSV_URL)
    kmz_bytes = fetch_bytes(KMZ_URL)

    # Parse CSV
    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    rows = [
        r for r in reader
        if "motor" in (r.get("VEHICLE_TYPE_DESCRIPTION_1", "") + " " + r.get("VEHICLE_TYPE_DESCRIPTION_2", "")).lower()
    ]
    if len(rows) < 5000:
        raise RuntimeError(f"Unexpectedly few motorcycle rows ({len(rows)}); aborting to avoid corrupting dataset.")

    # Parse KMZ coordinates
    with zipfile.ZipFile(io.BytesIO(kmz_bytes)) as z:
        kml_name = [n for n in z.namelist() if n.endswith(".kml")][0]
        kml = z.read(kml_name).decode("utf-8", errors="replace")

    coords = {}
    for m in re.finditer(
        r"<Placemark[\s\S]*?<name>([^<]+)</name>[\s\S]*?<coordinates>\s*([0-9.\-]+),([0-9.\-]+)",
        kml,
    ):
        coords[m.group(1).strip()] = (float(m.group(3)), float(m.group(2)))

    # Group by street + restriction
    groups = defaultdict(list)
    raw_td_pts = []
    raw_td_bays = 0
    missing_kmz = 0
    for r in rows:
        fid = r.get("FEATUREID", "").strip()
        if fid not in coords:
            missing_kmz += 1
            continue
        lat, lon = coords[fid]
        x = float(r["X_COOR"]) if r.get("X_COOR", "").strip() else 0.0
        y = float(r["Y_COOR"]) if r.get("Y_COOR", "").strip() else 0.0
        chi = r.get("STREET_NAME_CHI", "").strip()
        eng = r.get("STREET_NAME_ENG", "").strip().title()
        rem = " ".join(
            k.strip()
            for k in [
                r.get("OPERATIVE_HOUR_CHI", ""),
                r.get("IRNP_REMARKS_CHI", ""),
                r.get("OT_OPER_HR_DESC_CHI", ""),
                r.get("OT_IRNP_REMARKS_CHI", ""),
            ]
            if k.strip()
        )
        cap = int(r["CAPACITY"]) if r.get("CAPACITY", "").strip().isdigit() else 1
        raw_td_bays += cap
        raw_td_pts.append((lat, lon))
        groups[(chi, eng, rem)].append((lat, lon, cap, x, y))

    if missing_kmz:
        print(f"WARNING: {missing_kmz} motorcycle CSV rows missing from KMZ!")

    # Tight clustering (12m gap) + recursive radius split (max 28m from centroid)
    clusters = []
    max_cluster_radius = 0.0
    for (chi, eng, rem), pts in groups.items():
        visited = [False] * len(pts)
        for i in range(len(pts)):
            if visited[i]:
                continue
            stack = [i]
            visited[i] = True
            comp = []
            while stack:
                u = stack.pop()
                comp.append(pts[u])
                for v in range(len(pts)):
                    if not visited[v] and dist_m(pts[u][0], pts[u][1], pts[v][0], pts[v][1]) <= GAP_CLUSTER_M:
                        visited[v] = True
                        stack.append(v)

            for sub in split_oversized_component(comp):
                total_cap = sum(p[2] for p in sub)
                avg_lat = round(sum(p[0] * p[2] for p in sub) / total_cap, 6)
                avg_lon = round(sum(p[1] * p[2] for p in sub) / total_cap, 6)
                avg_x = round(sum(p[3] * p[2] for p in sub) / total_cap, 2)
                avg_y = round(sum(p[4] * p[2] for p in sub) / total_cap, 2)
                rad = max(dist_m(avg_lat, avg_lon, p[0], p[1]) for p in sub)
                if rad > max_cluster_radius:
                    max_cluster_radius = rad
                clusters.append({
                    "lat": avg_lat,
                    "lon": avg_lon,
                    "x": avg_x,
                    "y": avg_y,
                    "chi": chi,
                    "eng": eng,
                    "cap": total_cap,
                    "rem": rem,
                })

    # Enrich unnamed clusters (check prev_named within 25m first, else live GeoInfo Map)
    unnamed_fixed = 0
    for c in clusters:
        if c["chi"]:
            continue
        matched_name = None
        for ps in prev_named:
            if dist_m(c["lat"], c["lon"], ps[0], ps[1]) <= 25.0:
                matched_name = (ps[2], ps[3])
                break
        if matched_name:
            c["chi"], c["eng"] = matched_name
            unnamed_fixed += 1
        else:
            cn, en = lookup_street_name(c["x"], c["y"])
            if cn:
                unnamed_fixed += 1
            c["chi"] = cn or "路旁電單車位"
            c["eng"] = en or "On-Street Motorcycle Parking"

    td_spots = []
    for c in sorted(clusters, key=lambda k: (k["chi"], k["lat"], k["lon"])):
        item = [c["lat"], c["lon"], c["chi"], c["eng"], c["cap"]]
        if c["rem"]:
            item.append(c["rem"])
        td_spots.append(item)

    td_total_bays = sum(s[4] for s in td_spots)

    # STRICT INTEGRITY ASSERTIONS for TD data
    assert td_total_bays == raw_td_bays, f"TD bay mismatch! raw={raw_td_bays} vs clustered={td_total_bays}"
    assert max_cluster_radius <= MAX_CLUSTER_RADIUS_M + 0.5, f"Cluster radius exceeded cap: {max_cluster_radius:.2f}m"
    bad_coords = [s for s in td_spots if not in_hk(s[0], s[1])]
    assert not bad_coords, f"Found out-of-HK TD coordinates: {bad_coords[:3]}"

    # Supplement public OSM motorcycle parking >40m from any TD bay
    osm_spots, osm_live_ok = fetch_osm_supplement(raw_td_pts, prev_osm)
    osm_known_bays = sum(s[4] for s in osm_spots)

    new_spots = td_spots + osm_spots
    new_total_bays = td_total_bays + osm_known_bays
    prev_total_bays = prev_data.get("totalBays", sum(s[4] for s in prev_spots))

    # Print detailed audit report
    unnamed_after = sum(1 for s in td_spots if not s[2] or s[2] == "路旁電單車位")
    print(f"\n=== AUDIT SUMMARY ===")
    print(f"TD raw bays:          {raw_td_bays} (missing KMZ: {missing_kmz})")
    print(f"TD clustered bays:    {td_total_bays} across {len(td_spots)} spots (0 bays lost!)")
    print(f"Max bay-to-pin dist:  {max_cluster_radius:.1f}m (limit: {MAX_CLUSTER_RADIUS_M:.0f}m)")
    print(f"Unnamed TD spots:     {unnamed_after} (enriched: {unnamed_fixed})")
    print(f"OSM supplement spots: {len(osm_spots)} ({osm_known_bays} tagged bays, live={osm_live_ok})")
    print(f"TOTAL spots:          {len(new_spots)} | TOTAL known bays: {new_total_bays}")

    # Spot-check Cheung Sha Wan Sports Centre (22.33852, 114.15548)
    csw_near = sorted(
        [(round(dist_m(22.33852, 114.15548, s[0], s[1]), 1), s) for s in new_spots if dist_m(22.33852, 114.15548, s[0], s[1]) <= 220],
        key=lambda x: x[0],
    )
    print(f"\nSpots within 220m of 長沙灣體育館 ({len(csw_near)}):")
    for dm, s in csw_near:
        print(f"  {dm:5.1f}m | {s[2]} ({s[3]}) | {s[4]} 位 | ({s[0]}, {s[1]})")

    # Compare changes vs previous spots.json
    old_map = spot_signature(prev_spots)
    new_map = spot_signature(new_spots)
    changed_flag = new_spots != prev_spots

    added_details = []
    removed_details = []
    for k, cap in new_map.items():
        old_cap = old_map.get(k, 0)
        if cap > old_cap:
            added_details.append({"street": k[2], "diff": cap - old_cap})
    for k, cap in old_map.items():
        new_cap = new_map.get(k, 0)
        if cap > new_cap:
            removed_details.append({"street": k[2], "diff": cap - new_cap})

    added_bays = sum(x["diff"] for x in added_details)
    removed_bays = sum(x["diff"] for x in removed_details)

    if changed_flag:
        payload = {
            "updated": today_str,
            "totalBays": new_total_bays,
            "tdBays": td_total_bays,
            "tdSpots": len(td_spots),
            "osmSpots": len(osm_spots),
            "osmBays": osm_known_bays,
            "maxClusterRadiusM": round(max_cluster_radius, 1),
            "spots": new_spots,
        }
        with open(SPOTS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

        entry = {
            "date": today_str,
            "totalBays": new_total_bays,
            "deltaBays": new_total_bays - prev_total_bays,
            "addedBays": added_bays,
            "removedBays": removed_bays,
            "addedStreets": sorted(added_details, key=lambda x: -x["diff"])[:6],
            "removedStreets": sorted(removed_details, key=lambda x: -x["diff"])[:6],
        }
        changelog = [entry, *changelog][:15]
        with open(CHANGELOG_PATH, "w", encoding="utf-8") as f:
            json.dump(changelog, f, ensure_ascii=False, indent=2)

        if os.path.exists(SW_PATH):
            sw_txt = open(SW_PATH, encoding="utf-8").read()
            sw_txt = re.sub(
                r"const CACHE_NAME = 'hk-moto-parking-[^']*';",
                f"const CACHE_NAME = 'hk-moto-parking-{ts_compact}';",
                sw_txt,
                count=1,
            )
            with open(SW_PATH, "w", encoding="utf-8") as f:
                f.write(sw_txt)
        print(f"\nUPDATED! {len(prev_spots)} -> {len(new_spots)} spots | {prev_total_bays} -> {new_total_bays} known bays")
    else:
        if not os.path.exists(CHANGELOG_PATH):
            with open(CHANGELOG_PATH, "w", encoding="utf-8") as f:
                json.dump([], f, ensure_ascii=False, indent=2)
        print(f"\nNo changes ({new_total_bays} bays, {len(new_spots)} spots).")

    status = {
        "lastChecked": today_str,
        "lastCheckedAt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "dataUpdated": today_str if changed_flag else prev_data.get("updated", today_str),
        "totalBays": new_total_bays,
        "tdBays": td_total_bays,
        "totalSpots": len(new_spots),
        "tdSpots": len(td_spots),
        "osmSpots": len(osm_spots),
        "maxClusterRadiusM": round(max_cluster_radius, 1),
        "lastDelta": new_total_bays - prev_total_bays if changed_flag else 0,
        "source": "香港運輸署 第二代道路網絡 + OpenStreetMap 社區補充",
    }
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)

    print("Status saved:", status)


if __name__ == "__main__":
    main()
