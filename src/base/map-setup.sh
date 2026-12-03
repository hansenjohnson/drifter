#!/bin/bash
# Offline base map for the web app's map page (http://drifterbase.local/map), as the base user.
# Run by install-base.sh on every push; downloads only when the area changed or something is missing.
#
#   ~/drifter/map-setup.sh             # the area in base.env (MAP_CENTER, MAP_RADIUS_MI, MAP_MAXZOOM)
#   ~/drifter/map-setup.sh --refresh   # download the maps again (newer OpenStreetMap data, chart updates)
#
# Everything the page needs comes from the base station itself, so the map works on the water with
# no internet (on the hotspot or a boat's network):
# - area.pmtiles: OpenStreetMap vector tiles for a square MAP_RADIUS_MI miles around MAP_CENTER, cut
#   from Protomaps' daily planet build with `pmtiles extract` (only the area is downloaded, tens of MB)
# - the map library (MapLibre GL JS), its PMTiles reader and the Protomaps basemap style, pinned below
# - the style's icons (sprites) and Latin fonts (glyphs)
# - area.json: the area, for the page's starting view
# - chart.pmtiles: NOAA's nautical chart for the same area (chart-tiles.py: the Office of Coast Survey's
#   Chart Display Service, the official electronic charts in paper-chart symbols; ~16k tiles, ~400 MB
#   and 15-25 minutes the first time at MAP_CHART_MAXZOOM=16). Not for navigation. NOAA updates its
#   charts weekly; --refresh gets the latest.
# In MAP_DIR (default ~/data/map), outside ~/drifter so a push never deletes it. Needs the internet
# once; without it the map page says the map is missing and still shows the devices.

set -euo pipefail
DIR="$HOME/drifter"
[ -f "$DIR/base.env" ] && . "$DIR/base.env"
MAP_DIR=${MAP_DIR:-$HOME/data/map}
MAP_CENTER=${MAP_CENTER:-43.6591,-70.2568}  # Portland, Maine
MAP_RADIUS_MI=${MAP_RADIUS_MI:-15}
MAP_MAXZOOM=${MAP_MAXZOOM:-15}               # Protomaps' most detailed; the page zooms in further
MAP_CHART=${MAP_CHART:-1}                    # 0: no nautical chart
MAP_CHART_MAXZOOM=${MAP_CHART_MAXZOOM:-16}   # NOAA's most detailed; 15 is a quarter of the size (~100 MB)

PMTILES_VERSION=1.31.2
MAPLIBRE_VERSION=5.24.1   # 6.x is ES modules only; 5.x is one file with its worker built in
PMTILES_JS_VERSION=4.5.0
BASEMAPS_VERSION=5.7.2
BUILDS=https://build-metadata.protomaps.dev/builds.json
ASSETS=https://protomaps.github.io/basemaps-assets
FONTS=("Noto Sans Regular" "Noto Sans Medium" "Noto Sans Italic")
RANGES=(0-255 256-511 512-767 768-1023 8192-8447)  # Latin, accents, punctuation

REFRESH=0
[ "${1:-}" = "--refresh" ] && REFRESH=1

fetch() {  # URL PATH: download unless PATH is already there
    [ -s "$2" ] && return 0
    mkdir -p "$(dirname "$2")"
    curl -fsSL --retry 3 -m 120 -o "$2.part" "$1" && mv "$2.part" "$2"
}

# the area: a square 2 * radius across, as min lon, min lat, max lon, max lat
read -r BBOX AREA_JSON < <(python3 - "$MAP_CENTER" "$MAP_RADIUS_MI" "$MAP_MAXZOOM" <<'EOF'
import json, math, sys
lat, lon = (float(v) for v in sys.argv[1].split(","))
r_km = float(sys.argv[2]) * 1.609344
dlat = r_km / 111.32
dlon = r_km / (111.32 * math.cos(math.radians(lat)))
bbox = [round(lon - dlon, 5), round(lat - dlat, 5), round(lon + dlon, 5), round(lat + dlat, 5)]
area = {"center": [lat, lon], "radius_mi": float(sys.argv[2]), "maxzoom": int(sys.argv[3]), "bbox": bbox}
print(",".join(map(str, bbox)), json.dumps(area, separators=(",", ":")))
EOF
)

echo "== Map ($MAP_DIR: ${MAP_RADIUS_MI} mi around $MAP_CENTER)"
mkdir -p "$MAP_DIR"
get_assets() {  # the libraries and the style's sprites and fonts
    local A="$MAP_DIR/assets" f s font r
    fetch "https://unpkg.com/maplibre-gl@$MAPLIBRE_VERSION/dist/maplibre-gl.js" "$A/maplibre-gl-$MAPLIBRE_VERSION.js" || return 1
    fetch "https://unpkg.com/maplibre-gl@$MAPLIBRE_VERSION/dist/maplibre-gl.css" "$A/maplibre-gl-$MAPLIBRE_VERSION.css" || return 1
    fetch "https://unpkg.com/pmtiles@$PMTILES_JS_VERSION/dist/pmtiles.js" "$A/pmtiles-$PMTILES_JS_VERSION.js" || return 1
    fetch "https://unpkg.com/@protomaps/basemaps@$BASEMAPS_VERSION/dist/basemaps.js" "$A/basemaps-$BASEMAPS_VERSION.js" || return 1
    for f in light dark; do
        for s in "" @2x; do
            fetch "$ASSETS/sprites/v4/$f$s.json" "$A/sprites/v4/$f$s.json" || return 1
            fetch "$ASSETS/sprites/v4/$f$s.png" "$A/sprites/v4/$f$s.png" || return 1
        done
    done
    for font in "${FONTS[@]}"; do
        for r in "${RANGES[@]}"; do
            fetch "$ASSETS/fonts/${font// /%20}/$r.pbf" "$A/fonts/$font/$r.pbf" || return 1
        done
    done
    # which files the page loads (the versions above)
    printf '{"maplibre_js":"maplibre-gl-%s.js","maplibre_css":"maplibre-gl-%s.css","pmtiles_js":"pmtiles-%s.js","basemaps_js":"basemaps-%s.js"}\n' \
        "$MAPLIBRE_VERSION" "$MAPLIBRE_VERSION" "$PMTILES_JS_VERSION" "$BASEMAPS_VERSION" > "$A/versions.json"
}
if get_assets; then
    echo "  map library, icons and fonts ok"
else
    echo "  warning: could not download the map library (no internet?); the map page has no base map" >&2
    exit 0
fi

get_pmtiles() {  # the pmtiles tool (extracts the street map, packs the chart)
    PM="$HOME/.local/share/drifter-pmtiles/$PMTILES_VERSION/pmtiles"
    [ -x "$PM" ] && return 0
    local arch tmp
    case "$(uname -m)" in aarch64|arm64) arch=arm64 ;; x86_64) arch=x86_64 ;; *) arch=$(uname -m) ;; esac
    tmp=$(mktemp -d)
    if curl -fsSL --retry 3 -m 300 -o "$tmp/p.tgz" \
        "https://github.com/protomaps/go-pmtiles/releases/download/v$PMTILES_VERSION/go-pmtiles_${PMTILES_VERSION}_Linux_$arch.tar.gz"; then
        tar -xzf "$tmp/p.tgz" -C "$tmp" pmtiles
        install -D -m 755 "$tmp/pmtiles" "$PM"
    fi
    rm -rf "$tmp"
    [ -x "$PM" ] || { echo "  warning: could not download pmtiles; no map tiles" >&2; return 1; }
}

same_area() {  # JSON_FILE WANTED_JSON: is the file's area (without its download stamp) the wanted one?
    local have
    have=$(python3 -c 'import json, sys; a = json.load(open(sys.argv[1])); [a.pop(k, None) for k in ("build", "date")]; print(json.dumps(a, separators=(",", ":")))' \
        "$1" 2>/dev/null || true)
    [ "$have" = "$2" ]
}

street_tiles() {  # area.pmtiles: OpenStreetMap from Protomaps, only if the area changed (or --refresh)
    if [ "$REFRESH" -eq 0 ] && [ -s "$MAP_DIR/area.pmtiles" ] && same_area "$MAP_DIR/area.json" "$AREA_JSON"; then
        echo "  street map up to date ($(du -h "$MAP_DIR/area.pmtiles" | cut -f1), $(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("build", "?"))' "$MAP_DIR/area.json"))"
        return 0
    fi
    local build
    build=$(curl -fsSL -m 30 "$BUILDS" | python3 -c 'import json, sys; print(json.load(sys.stdin)[-1]["key"])' || true)
    [ -n "$build" ] || { echo "  warning: could not find the latest Protomaps build (no internet?); no street map" >&2; return 0; }
    echo "  extracting $BBOX (zoom 0-$MAP_MAXZOOM) from Protomaps build $build"
    if "$PM" extract "https://build.protomaps.com/$build" "$MAP_DIR/area.pmtiles.part" \
            --bbox="$BBOX" --maxzoom="$MAP_MAXZOOM" > "$MAP_DIR/extract.log" 2>&1; then
        mv "$MAP_DIR/area.pmtiles.part" "$MAP_DIR/area.pmtiles"
        python3 -c 'import json, sys; a = json.loads(sys.argv[1]); a["build"] = sys.argv[2].removesuffix(".pmtiles"); print(json.dumps(a))' \
            "$AREA_JSON" "$build" > "$MAP_DIR/area.json"
        echo "  wrote area.pmtiles ($(du -h "$MAP_DIR/area.pmtiles" | cut -f1))"
    else
        rm -f "$MAP_DIR/area.pmtiles.part"
        echo "  warning: pmtiles extract failed (see $MAP_DIR/extract.log); keeping the old street map, if any" >&2
    fi
}

chart_tiles() {  # chart.pmtiles: NOAA's nautical chart, only if the area or zoom changed (or --refresh)
    local want
    want=$(python3 -c 'import json, sys; print(json.dumps({"bbox": [float(v) for v in sys.argv[1].split(",")], "maxzoom": int(sys.argv[2])}, separators=(",", ":")))' \
        "$BBOX" "$MAP_CHART_MAXZOOM")
    if [ "$REFRESH" -eq 0 ] && [ -s "$MAP_DIR/chart.pmtiles" ] && same_area "$MAP_DIR/chart.json" "$want"; then
        echo "  nautical chart up to date ($(du -h "$MAP_DIR/chart.pmtiles" | cut -f1), $(python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get("date", "?"))' "$MAP_DIR/chart.json"))"
        return 0
    fi
    # a different area or zoom, or --refresh: start over; otherwise carry on with an unfinished download
    if [ -f "$MAP_DIR/chart.mbtiles" ] && { [ "$REFRESH" -eq 1 ] || ! same_area "$MAP_DIR/chart.want.json" "$want"; }; then
        rm -f "$MAP_DIR/chart.mbtiles"
    fi
    echo "$want" > "$MAP_DIR/chart.want.json"
    echo "  NOAA nautical chart, zoom 2-$MAP_CHART_MAXZOOM (the first time takes a while; safe to interrupt and rerun)"
    if ! python3 "$DIR/chart-tiles.py" --bbox="$BBOX" --maxzoom="$MAP_CHART_MAXZOOM" --out "$MAP_DIR/chart.mbtiles"; then
        echo "  warning: some chart tiles failed (no internet?); run ~/drifter/map-setup.sh again to finish" >&2
        [ -s "$MAP_DIR/chart.pmtiles" ] && echo "  keeping the old chart" >&2
        return 0
    fi
    if "$PM" convert "$MAP_DIR/chart.mbtiles" "$MAP_DIR/chart.pmtiles.part" > "$MAP_DIR/convert.log" 2>&1; then
        mv "$MAP_DIR/chart.pmtiles.part" "$MAP_DIR/chart.pmtiles"
        python3 -c 'import json, sys, time; a = json.loads(sys.argv[1]); a["date"] = time.strftime("%Y-%m-%d"); print(json.dumps(a))' \
            "$want" > "$MAP_DIR/chart.json"
        rm -f "$MAP_DIR/chart.mbtiles" "$MAP_DIR/chart.want.json"
        echo "  wrote chart.pmtiles ($(du -h "$MAP_DIR/chart.pmtiles" | cut -f1))"
    else
        rm -f "$MAP_DIR/chart.pmtiles.part"
        echo "  warning: pmtiles convert failed (see $MAP_DIR/convert.log)" >&2
    fi
}

get_pmtiles || exit 0
street_tiles
if [ "$MAP_CHART" = 1 ]; then chart_tiles; else echo "  nautical chart off (MAP_CHART=0)"; fi
