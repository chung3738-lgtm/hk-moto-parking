#!/usr/bin/env python3
"""
Daily updater for Hong Kong Transport Department on-street motorcycle parking spaces (骨位).
Downloads ON_STREET_PARK.csv + ON_STREET_PARK_PT.kmz from data.gov.hk, clusters bays into
bone spot groups, detects diffs vs previous spots.json, bumps sw.js cache version when changed,
and writes status.json + changelog.json.
"""
import csv
import datetime as dt
import io
import json
import math
import os
import re
import urllib.request
import zipfile
from collections import defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV_URL = "https://static.data.gov.hk/td/road-network-v2/ON_STREET_PARK.csv"
KMZ_URL = "https://static.data.gov.hk/td/road-network-v2/ON_STREET_PARK_PT.kmz"

SPOTS_PATH = os.path.join(ROOT, "spots.json")
STATUS_PATH = os.path.join(ROOT, "status.json")
CHANGELOG_PATH = os.path.join(ROOT, "changelog.json")
SW_PATH = os.path.join(ROOT, "sw.js")

HKT = dt.timezone(dt.timedelta(hours=8))


def fetch_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "HKMotoParkingUpdater/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def lookup_street_name(x: float, y: float):
    if not x or not y:
        return "", ""
    url = f"https://www.map.gov.hk/gs/api/v1.0.0/identify?x={x}&y={y}&lang=zh"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "HKMotoParkingUpdater/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for res in data.get("results", []):
            if res.get("type") == "ADDRESS":
                for info in res.get("addressInfo", []):
                    cn = (info.get("cname") or "").strip()
                    en = (info.get("ename") or "").strip().title()
                    if cn or en:
                        return cn or en, en or cn
        for res in data.get("results", []):
            for info in res.get("addressInfo", []):
                cn = (info.get("cname") or "").strip()
                en = (info.get("ename") or "").strip().title()
                if cn or en:
                    return cn or en, en or cn
    except Exception:
        pass
    return "", ""


def load_json(path: str, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def spot_signature(spot_list):
    """Map rounded coordinate+name key -> capacity for readable diffing."""
    m = {}
    for s in spot_list:
        key = (round(s[0], 4), round(s[1], 4), s[2])
        m[key] = m.get(key, 0) + int(s[4])
    return m


def main():
    now_hkt = dt.datetime.now(HKT)
    today_str = now_hkt.strftime("%Y-%m-%d")
    ts_compact = now_hkt.strftime("%Y%m%d%H%M")

    prev_data = load_json(SPOTS_PATH, {"updated": today_str, "totalBays": 0, "spots": []})
    prev_spots = prev_data.get("spots", [])
    prev_named = [s for s in prev_spots if s[2] and s[2] != "路旁電單車位"]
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
    for r in rows:
        fid = r.get("FEATUREID", "").strip()
        if fid not in coords:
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
        groups[(chi, eng, rem)].append((lat, lon, cap, x, y))

    # Cluster within 55m
    clusters = []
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
                    if not visited[v] and dist_m(pts[u][0], pts[u][1], pts[v][0], pts[v][1]) <= 55.0:
                        visited[v] = True
                        stack.append(v)
            total_cap = sum(p[2] for p in comp)
            avg_lat = round(sum(p[0] * p[2] for p in comp) / total_cap, 6)
            avg_lon = round(sum(p[1] * p[2] for p in comp) / total_cap, 6)
            avg_x = round(sum(p[3] * p[2] for p in comp) / total_cap, 2)
            avg_y = round(sum(p[4] * p[2] for p in comp) / total_cap, 2)
            clusters.append({"lat": avg_lat, "lon": avg_lon, "x": avg_x, "y": avg_y, "chi": chi, "eng": eng, "cap": total_cap, "rem": rem})

    # Reuse previously enriched street names for unnamed clusters, fallback to live API
    for c in clusters:
        if c["chi"]:
            continue
        matched_name = None
        for ps in prev_named:
            if dist_m(c["lat"], c["lon"], ps[0], ps[1]) <= 60.0:
                matched_name = (ps[2], ps[3])
                break
        if matched_name:
            c["chi"], c["eng"] = matched_name
        else:
            cn, en = lookup_street_name(c["x"], c["y"])
            c["chi"] = cn or "路旁電單車位"
            c["eng"] = en or "On-Street Motorcycle Parking"

    new_spots = []
    for c in sorted(clusters, key=lambda k: (k["chi"], k["lat"], k["lon"])):
        item = [c["lat"], c["lon"], c["chi"], c["eng"], c["cap"]]
        if c["rem"]:
            item.append(c["rem"])
        new_spots.append(item)

    new_total_bays = sum(s[4] for s in new_spots)
    prev_total_bays = sum(s[4] for s in prev_spots)

    # Compare changes
    old_map = spot_signature(prev_spots)
    new_map = spot_signature(new_spots)
    changed_flag = (new_spots != prev_spots)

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
        with open(SPOTS_PATH, "w", encoding="utf-8") as f:
            json.dump(
                {"updated": today_str, "totalBays": new_total_bays, "spots": new_spots},
                f,
                ensure_ascii=False,
                separators=(",", ":"),
            )

        # Record changelog entry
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

        # Bump service worker cache version so phones immediately fetch new spots.json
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
        print(f"UPDATED! {prev_total_bays} -> {new_total_bays} bays (+{added_bays} / -{removed_bays})")
    else:
        # Ensure changelog exists
        if not os.path.exists(CHANGELOG_PATH):
            with open(CHANGELOG_PATH, "w", encoding="utf-8") as f:
                json.dump([], f, ensure_ascii=False, indent=2)
        print(f"No changes in TD data ({new_total_bays} bays, {len(new_spots)} spots).")

    status = {
        "lastChecked": today_str,
        "lastCheckedAt": now_hkt.strftime("%Y-%m-%d %H:%M HKT"),
        "dataUpdated": today_str if changed_flag else prev_data.get("updated", today_str),
        "totalBays": new_total_bays,
        "totalSpots": len(new_spots),
        "lastDelta": new_total_bays - prev_total_bays if changed_flag else 0,
        "source": "香港運輸署 第二代道路網絡 (data.gov.hk)",
    }
    with open(STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)

    print("Status saved:", status)


if __name__ == "__main__":
    main()
