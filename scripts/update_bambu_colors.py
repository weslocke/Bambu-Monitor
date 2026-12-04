#!/usr/bin/env python3
"""Generates bambu_colors_data.json: the names and order codes of Bambu's filament colours.

Source: the colour list of Bambu Studio (https://github.com/bambulab/BambuStudio, AGPL). Only the filament id,
the colour, its English name and its order code are taken over.

Usage (from the project folder): python3 scripts/update_bambu_colors.py
"""
import json
import urllib.request
from pathlib import Path

URL = "https://raw.githubusercontent.com/bambulab/BambuStudio/master/resources/profiles/BBL/filament/filaments_color_codes.json"
OUT = Path(__file__).resolve().parent.parent / "bambu_colors_data.json"

if __name__ == "__main__":
    with urllib.request.urlopen(URL, timeout=30) as resp:
        data = json.loads(resp.read(5 * 1024 * 1024))["data"]
    out = {}
    for e in data:
        key = "-".join(sorted(c.lstrip("#").upper() for c in e["fila_color"]))
        out.setdefault(e["fila_id"], {})[key] = f"{e['fila_color_name']['en'].strip()} ({e['fila_color_code']})"
    OUT.write_text(json.dumps(out, indent=0, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{sum(map(len, out.values()))} of {len(data)} colours written to {OUT.name}")
