# edge_probe.py — build 1.1 (2026-12-21): one-off (1.1: output committed to tools/out). Prints the SHAPE of NHL EDGE responses (keys, array lengths, one element)
# for Quinn Hughes (8480800), to see whether any endpoint gives per-game or per-period skating distance / speed.
import json, requests
B = "https://api-web.nhle.com/v1/edge"
for path in ("skater-skating-distance-detail/8480800/now", "skater-skating-speed-detail/8480800/now",
             "skater-detail/8480800/now", "skater-zone-time/8480800/now", "team-skating-distance-detail/23/now"):
    print("=" * 30, path)
    try:
        r = requests.get(f"{B}/{path}", timeout=30); r.raise_for_status(); d = r.json()
    except Exception as e:
        print("ERROR", e); continue
    def walk(x, pre="", depth=0):
        if isinstance(x, dict):
            for k, v in x.items():
                if isinstance(v, (dict, list)): print(f"{pre}{k}: {type(v).__name__}" + (f"[{len(v)}]" if isinstance(v, list) else "")); walk(v, pre + "  ", depth + 1)
                else: print(f"{pre}{k} = {str(v)[:60]}")
        elif isinstance(x, list) and x:
            print(f"{pre}[0] ->"); walk(x[0], pre + "  ", depth + 1)
    walk(d)
