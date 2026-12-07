#!/usr/bin/env python3
"""Generate and verify a monochrome 3D axonometric contribution depth field SVG.

Privacy & verification guarantees:
- Only aggregate contribution calendar counts and levels are requested.
- Repository names, commit messages, and private metadata are never queried.
- Daily snapshots live only in temporary runner storage and are never published.
- Error messages never disclose credentials or raw API response bodies.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape

GRAPHQL_URL = "https://api.github.com/graphql"
SVG_NS = "http://www.w3.org/2000/svg"

QUERY = """query($login: String!, $from: DateTime, $to: DateTime) {
  viewer { login }
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      startedAt
      endedAt
      restrictedContributionsCount
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            weekday
            contributionCount
            contributionLevel
          }
        }
      }
    }
  }
}"""

LEVELS = {
    "NONE": 0,
    "FIRST_QUARTILE": 1,
    "SECOND_QUARTILE": 2,
    "THIRD_QUARTILE": 3,
    "FOURTH_QUARTILE": 4,
}

# Canvas and axonometric projection parameters (exact 5:1 architectural ribbon)
CANVAS_W = 960
CANVAS_H = 192
STEP_X = 16.6
STEP_YX = -9.6
STEP_YY = 8.2
TILE_UX = 12.8
TILE_VX = -7.2
TILE_VY = 6.15
BASE_Y = 118.0
ZERO_H = 2.6
MIN_ACTIVE_H = 8.0
MAX_ACTIVE_H = 76.0
CYCLE_SECONDS = 10.0
SWEEP_SECONDS = 5.8

THEMES = {
    "light": {
        "filename": "contribution-terrain-light.svg",
        "meta": "#6E7781",
        "datum": "#D0D7DE",
        "beam": "#1F2328",
        "beam_edge": "#111418",
        "scan_cap": "#FFFFFF",
        "cap_opacity": "0.52",
        "rim": "rgba(255,255,255,0.28)",
        "levels": {
            0: ("#F3F5F7", "#E6EAEE", "#D8DEE4"),
            1: ("#D2D8E0", "#B7C0CB", "#9AA5B2"),
            2: ("#9AA4B0", "#7B8694", "#616C79"),
            3: ("#57606A", "#3E464F", "#2A3138"),
            4: ("#24292F", "#161B22", "#0A0D12"),
        },
    },
    "dark": {
        "filename": "contribution-terrain-dark.svg",
        "meta": "#8B949E",
        "datum": "#30363D",
        "beam": "#F0F6FC",
        "beam_edge": "#FFFFFF",
        "scan_cap": "#FFFFFF",
        "cap_opacity": "0.62",
        "rim": "rgba(255,255,255,0.14)",
        "levels": {
            0: ("#1C222B", "#161B22", "#11161D"),
            1: ("#343D4A", "#262E39", "#1B212A"),
            2: ("#606B7A", "#485260", "#353D48"),
            3: ("#A1ABB8", "#7E8896", "#5E6774"),
            4: ("#F0F4F8", "#C8D1DC", "#95A0AE"),
        },
    },
}


def fetch_calendar(
    token: str,
    login: str,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    payload = json.dumps(
        {
            "query": QUERY,
            "variables": {"login": login, "from": start, "to": end},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "white-xr-contribution-terrain",
        },
        method="POST",
    )
    result = None
    scopes: set[str] = set()
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw_scopes = response.headers.get("X-OAuth-Scopes", "")
                scopes = {
                    part for part in raw_scopes.replace(" ", "").split(",") if part
                }
                result = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise RuntimeError(
                    f"GitHub aggregate request failed: HTTP {error.code}"
                ) from None
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise RuntimeError(
                    "GitHub aggregate request timed out or could not connect"
                ) from None
        time.sleep(2**attempt)

    if not isinstance(result, dict):
        raise RuntimeError("GitHub aggregate request returned an invalid payload")
    if result.get("errors"):
        raise RuntimeError(
            "GitHub GraphQL returned errors; response omitted for privacy"
        )

    data = result.get("data") or {}
    viewer = data.get("viewer") or {}
    user = data.get("user")
    if not user:
        raise RuntimeError("GitHub user data missing from GraphQL response")

    collection = user["contributionsCollection"]
    calendar_node = collection["contributionCalendar"]
    days = [
        {
            "date": day["date"],
            "x": week_index,
            "y": day["weekday"],
            "count": day["contributionCount"],
            "level": LEVELS[day["contributionLevel"]],
        }
        for week_index, week in enumerate(calendar_node["weeks"])
        for day in week["contributionDays"]
    ]
    total = calendar_node["totalContributions"]
    if not days or sum(day["count"] for day in days) != total:
        raise RuntimeError("Calendar total does not match daily contribution counts")

    return {
        "owner_matches": viewer.get("login", "").lower() == login.lower(),
        "read_user_scope": bool({"read:user", "user"} & scopes),
        "repo_scope": "repo" in scopes,
        "started_at": collection["startedAt"],
        "ended_at": collection["endedAt"],
        "total": total,
        "restricted": collection["restrictedContributionsCount"],
        "active_days": sum(1 for day in days if day["count"] > 0),
        "days": days,
    }


def check_visibility(source: dict, baseline: dict) -> int:
    if not source["owner_matches"]:
        raise RuntimeError("SNAKE_TOKEN must belong to the profile owner")
    if not source["read_user_scope"]:
        raise RuntimeError(
            "SNAKE_TOKEN needs a classic PAT with read:user (or user); "
            "repo alone is insufficient"
        )

    source_dates = {day["date"] for day in source["days"]}
    base_dates = {day["date"] for day in baseline["days"]}
    if source_dates != base_dates:
        raise RuntimeError(
            "Calendar date ranges changed during verification; retry the workflow"
        )

    additional = source["total"] - baseline["total"]
    if additional < 0:
        raise RuntimeError(
            "Owner calendar total is below the workflow-token total; retry"
        )

    if (
        additional <= 0
        and source["restricted"] <= 0
        and baseline["restricted"] <= 0
    ):
        raise RuntimeError(
            "No private-contribution coverage could be verified; "
            "check profile visibility and SNAKE_TOKEN. Keeping previous images"
        )
    return additional


def elevation_height(count: int, max_count: int) -> float:
    if count <= 0 or max_count <= 0:
        return ZERO_H
    log_norm = math.log1p(count) / math.log1p(max_count)
    pow_norm = (count / max_count) ** 0.65
    blended = 0.6 * log_norm + 0.4 * pow_norm
    return round(MIN_ACTIVE_H + (MAX_ACTIVE_H - MIN_ACTIVE_H) * blended, 2)


def fmt_pts(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.2f},{y:.2f}" for x, y in points)


def header_metrics_text(source: dict) -> str:
    return f"{source['total']:,} CONTRIBS · {source['active_days']}D"


def render_svg(source: dict, theme_name: str) -> str:
    theme = THEMES[theme_name]
    days = source["days"]
    num_weeks = max(day["x"] for day in days) + 1
    max_count = max((day["count"] for day in days), default=0)

    # Center the 3D slab horizontally across the canvas regardless of 52 or 53 weeks
    min_rel_x = 6 * STEP_YX + TILE_VX
    max_rel_x = (num_weeks - 1) * STEP_X + TILE_UX
    origin_x = (CANVAS_W - (max_rel_x - min_rel_x)) / 2.0 - min_rel_x

    # Datum plate corners (subtle CAD ground reference directly beneath the slab)
    pad_x = 6.0
    pad_y = 4.0
    d0 = (origin_x - pad_x, BASE_Y - pad_y)
    d1 = (origin_x + (num_weeks - 1) * STEP_X + TILE_UX + pad_x, BASE_Y - pad_y)
    d2 = (
        origin_x + (num_weeks - 1) * STEP_X + TILE_UX + 6 * STEP_YX + TILE_VX + pad_x,
        BASE_Y + 6 * STEP_YY + TILE_VY + pad_y,
    )
    d3 = (
        origin_x + 6 * STEP_YX + TILE_VX - pad_x,
        BASE_Y + 6 * STEP_YY + TILE_VY + pad_y,
    )

    # Subtle quarter-year guide ticks along the front datum edge
    ticks: list[str] = []
    for week_mark in (0, num_weeks // 4, num_weeks // 2, (3 * num_weeks) // 4, num_weeks - 1):
        tx = origin_x + week_mark * STEP_X + 6 * STEP_YX + TILE_VX + TILE_UX * 0.5
        ty = BASE_Y + 6 * STEP_YY + TILE_VY + pad_y
        ticks.append(
            f'<line x1="{tx:.2f}" y1="{ty:.2f}" x2="{tx - 2.2:.2f}" y2="{ty + 4.2:.2f}" class="datum-tick"/>'
        )

    # Strict painter's order: back-to-front (y ascending), left-to-right (x ascending)
    ordered_days = sorted(days, key=lambda item: (item["y"], item["x"]))
    cell_elements: list[str] = []
    for day in ordered_days:
        x_idx = day["x"]
        y_idx = day["y"]
        level = day["level"]
        height = elevation_height(day["count"], max_count)

        bx = origin_x + x_idx * STEP_X + y_idx * STEP_YX
        by = BASE_Y + y_idx * STEP_YY

        # Base footprint corners
        b1 = (bx + TILE_UX, by)
        b2 = (bx + TILE_UX + TILE_VX, by + TILE_VY)
        b3 = (bx + TILE_VX, by + TILE_VY)

        # Extruded top face corners
        t0 = (bx, by - height)
        t1 = (bx + TILE_UX, by - height)
        t2 = (bx + TILE_UX + TILE_VX, by + TILE_VY - height)
        t3 = (bx + TILE_VX, by + TILE_VY - height)

        front_poly = fmt_pts([t3, t2, b2, b3])
        side_poly = fmt_pts([t1, t2, b2, b1])
        top_poly = fmt_pts([t0, t1, t2, t3])

        parts = [
            f'<g class="cell l{level}" data-x="{x_idx}" data-y="{y_idx}" data-l="{level}">',
            f'<polygon class="f" points="{front_poly}"/>',
            f'<polygon class="s" points="{side_poly}"/>',
            f'<polygon class="t" points="{top_poly}"/>',
        ]
        if level > 0:
            parts.append(f'<polygon class="sc w{x_idx}" points="{top_poly}"/>')
        parts.append("</g>")
        cell_elements.append("".join(parts))

    # Depth scan beam geometry (slanted structured-light sheet aligned with weekday axis)
    beam_dx = 6 * STEP_YX + TILE_VX
    beam_dy = 6 * STEP_YY + TILE_VY
    beam_x0 = origin_x + TILE_UX * 0.5
    beam_y0 = BASE_Y - 1.5
    beam_x1 = beam_x0 + beam_dx
    beam_y1 = beam_y0 + beam_dy + 3.0
    curtain_h = 68.0
    beam_sheet = fmt_pts(
        [
            (beam_x0, beam_y0 - curtain_h),
            (beam_x1, beam_y1 - curtain_h),
            (beam_x1, beam_y1),
            (beam_x0, beam_y0),
        ]
    )
    sweep_span = (num_weeks - 1) * STEP_X

    # Precomputed CSS variables and per-week scan delays
    palette_vars = [
        f"--meta:{theme['meta']}",
        f"--datum:{theme['datum']}",
        f"--beam:{theme['beam']}",
        f"--beam-edge:{theme['beam_edge']}",
        f"--scan-cap:{theme['scan_cap']}",
        f"--cap-op:{theme['cap_opacity']}",
        f"--rim:{theme['rim']}",
    ]
    level_rules: list[str] = []
    for level_idx, (top_c, front_c, side_c) in theme["levels"].items():
        palette_vars.append(f"--l{level_idx}t:{top_c}")
        palette_vars.append(f"--l{level_idx}f:{front_c}")
        palette_vars.append(f"--l{level_idx}s:{side_c}")
        top_rim = ";stroke:var(--rim);stroke-width:0.35" if level_idx > 0 else ""
        level_rules.append(
            f".l{level_idx} .t{{fill:var(--l{level_idx}t){top_rim}}}"
            f".l{level_idx} .f{{fill:var(--l{level_idx}f)}}"
            f".l{level_idx} .s{{fill:var(--l{level_idx}s)}}"
        )

    denom = max(1, num_weeks - 1)
    delay_rules = [
        f".w{w}{{animation-delay:{(w / denom) * SWEEP_SECONDS:.2f}s}}"
        for w in range(num_weeks)
    ]

    metrics_label = header_metrics_text(source)
    css = (
        f":root{{{';'.join(palette_vars)};}}"
        'text{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;'
        "fill:var(--meta);font-size:10px;letter-spacing:1.4px;}"
        ".datum{fill:none;stroke:var(--datum);stroke-width:0.9;opacity:0.8;}"
        ".datum-tick{stroke:var(--datum);stroke-width:0.9;opacity:0.9;}"
        ".cell polygon{shape-rendering:geometricPrecision;}"
        + "".join(level_rules)
        + ".sc{fill:var(--scan-cap);opacity:0;"
        f"animation:cap-scan {CYCLE_SECONDS:.1f}s linear infinite;}}"
        + "".join(delay_rules)
        + f".beam{{animation:beam-sweep {CYCLE_SECONDS:.1f}s linear infinite;}}"
        ".beam-line{stroke:var(--beam-edge);stroke-width:1.1;stroke-linecap:round;opacity:0.62;}"
        "@keyframes cap-scan{"
        "0%,100%{opacity:0}"
        "2.2%{opacity:var(--cap-op)}"
        "8.5%{opacity:0}"
        "}"
        "@keyframes beam-sweep{"
        "0%{transform:translateX(0px);opacity:0}"
        "3%{transform:translateX(16px);opacity:0.95}"
        f"55%{{transform:translateX({sweep_span - 16:.2f}px);opacity:0.95}}"
        f"58%{{transform:translateX({sweep_span:.2f}px);opacity:0}}"
        f"100%{{transform:translateX({sweep_span:.2f}px);opacity:0}}"
        "}"
        "@media (prefers-reduced-motion:reduce){.sc,.beam{animation:none;opacity:0;}}"
    )

    grad_id = f"beam-grad-{theme_name}"
    return (
        f'<svg xmlns="{SVG_NS}" width="{CANVAS_W}" height="{CANVAS_H}" '
        f'viewBox="0 0 {CANVAS_W} {CANVAS_H}" role="img" aria-labelledby="title desc">'
        f'<title id="title">WHITE-XR 52-week 3D depth field</title>'
        f'<desc id="desc">Axonometric 3D monochrome contribution elevation field: {escape(metrics_label)}.</desc>'
        f"<defs>"
        f'<linearGradient id="{grad_id}" x1="0%" y1="0%" x2="0%" y2="100%">'
        f'<stop offset="0%" stop-color="{theme["beam"]}" stop-opacity="0"/>'
        f'<stop offset="60%" stop-color="{theme["beam"]}" stop-opacity="0.06"/>'
        f'<stop offset="100%" stop-color="{theme["beam"]}" stop-opacity="0.16"/>'
        f"</linearGradient>"
        f"</defs>"
        f"<style>{css}</style>"
        f'<text x="2" y="14" class="meta-left">52W DEPTH FIELD</text>'
        f'<text x="{CANVAS_W - 2}" y="14" text-anchor="end" class="meta-right">{escape(metrics_label)}</text>'
        f'<polygon class="datum" points="{fmt_pts([d0, d1, d2, d3])}"/>'
        f'{"".join(ticks)}'
        f'<g class="beam">'
        f'<line class="beam-line" x1="{beam_x0:.2f}" y1="{beam_y0:.2f}" x2="{beam_x1:.2f}" y2="{beam_y1:.2f}"/>'
        f"</g>"
        f'<g class="terrain">{"".join(cell_elements)}</g>'
        f'<g class="beam">'
        f'<polygon points="{beam_sheet}" fill="url(#{grad_id})"/>'
        f"</g>"
        f"</svg>\n"
    )


def parse_svg_cells(svg_bytes: bytes, theme_name: str) -> tuple[dict[tuple[int, int], int], str]:
    theme = THEMES[theme_name]
    root = ET.fromstring(svg_bytes)
    style = root.find(f"{{{SVG_NS}}}style")
    if style is None or "@keyframes cap-scan" not in (style.text or "") or "@keyframes beam-sweep" not in (style.text or ""):
        raise RuntimeError(f"Missing SVG scan animation in {theme['filename']}")

    css = style.text or ""
    expected_vars = [
        ("meta", theme["meta"]),
        ("datum", theme["datum"]),
        ("beam", theme["beam"]),
        ("scan-cap", theme["scan_cap"]),
    ]
    for level_idx, (top_c, front_c, side_c) in theme["levels"].items():
        expected_vars.extend(
            [
                (f"l{level_idx}t", top_c),
                (f"l{level_idx}f", front_c),
                (f"l{level_idx}s", side_c),
            ]
        )
    for key, color in expected_vars:
        if not re.search(r"--" + re.escape(key) + r":" + re.escape(color) + r"[;}]", css, re.I):
            raise RuntimeError(f"SVG monochrome palette changed in {theme['filename']}")

    meta_right = ""
    for text_el in root.findall(f"{{{SVG_NS}}}text"):
        if text_el.get("class") == "meta-right":
            meta_right = (text_el.text or "").strip()

    grid: dict[tuple[int, int], int] = {}
    for group in root.findall(f".//{{{SVG_NS}}}g"):
        classes = (group.get("class") or "").split()
        if "cell" not in classes:
            continue
        x_val = int(group.get("data-x", "-1"))
        y_val = int(group.get("data-y", "-1"))
        level_val = int(group.get("data-l", "-1"))
        if x_val < 0 or y_val < 0 or y_val > 6 or level_val not in range(5):
            raise RuntimeError(f"Invalid cell metadata in {theme['filename']}")
        if f"l{level_val}" not in classes:
            raise RuntimeError(f"Cell level class mismatch in {theme['filename']}")

        polys = group.findall(f"{{{SVG_NS}}}polygon")
        expected_polys = 4 if level_val > 0 else 3
        if len(polys) != expected_polys:
            raise RuntimeError(f"Unexpected cell polygon count in {theme['filename']}")

        pos = (x_val, y_val)
        if pos in grid:
            raise RuntimeError(f"Duplicate terrain cell in {theme['filename']}")
        grid[pos] = level_val

    return grid, meta_right


def verify_outputs(snapshot: dict, output_dir: Path) -> dict:
    source = snapshot["source"]
    additional = check_visibility(source, snapshot["baseline"])
    expected_grid = {(day["x"], day["y"]): day["level"] for day in source["days"]}
    expected_meta = header_metrics_text(source)
    hashes: dict[str, str] = {}

    for theme_name, theme in THEMES.items():
        filename = theme["filename"]
        raw = (output_dir / filename).read_bytes()
        grid, meta_right = parse_svg_cells(raw, theme_name)
        if grid != expected_grid:
            raise RuntimeError(
                f"SVG cells differ from the verified calendar in {filename}"
            )
        if meta_right != expected_meta:
            raise RuntimeError(
                f"SVG metrics header differs from the verified calendar in {filename}"
            )
        hashes[filename] = hashlib.sha256(raw).hexdigest()

    return {
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "total_contributions": source["total"],
        "workflow_token_contributions": snapshot["baseline"]["total"],
        "additional_contributions_with_owner_token": additional,
        "restricted_contributions": source["restricted"],
        "workflow_token_restricted_contributions": snapshot["baseline"]["restricted"],
        "active_days": source["active_days"],
        "verified_cells_per_svg": len(expected_grid),
        "from": source["days"][0]["date"],
        "to": source["days"][-1]["date"],
        "calendar_sha256": hashlib.sha256(
            json.dumps(source["days"], sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "svg_sha256": hashes,
    }


def generate_from_source(source: dict, output_dir: Path) -> list[Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for theme_name, theme in THEMES.items():
        target = output_dir / theme["filename"]
        target.write_text(render_svg(source, theme_name), encoding="utf-8")
        written.append(target)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["snapshot", "generate", "verify"])
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()

    if args.mode == "snapshot":
        token = os.environ.get("SNAKE_TOKEN")
        if not token:
            raise RuntimeError(
                "SNAKE_TOKEN is missing; refusing a silent public-only fallback"
            )
        login = os.environ["PROFILE_LOGIN"]
        source = fetch_calendar(token, login)
        baseline = fetch_calendar(
            os.environ["ACTIONS_TOKEN"],
            login,
            source["started_at"],
            source["ended_at"],
        )
        additional = check_visibility(source, baseline)
        data = {"source": source, "baseline": baseline}
        args.snapshot.parent.mkdir(parents=True, exist_ok=True)
        args.snapshot.write_text(json.dumps(data), encoding="utf-8")
        for label, item in data.items():
            summary = {k: v for k, v in item.items() if k != "days"}
            print(f"{label}: {json.dumps(summary, sort_keys=True)}")
        print(f"Additional contributions with owner token: {additional}")
    elif args.mode == "generate":
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        source = snapshot["source"] if "source" in snapshot else snapshot
        for path in generate_from_source(source, args.output_dir):
            print(f"generated {path}")
    else:
        snapshot = json.loads(args.snapshot.read_text(encoding="utf-8"))
        result = verify_outputs(snapshot, args.output_dir)
        report = json.dumps(result, indent=2) + "\n"
        (args.output_dir / "terrain-verification.json").write_text(
            report, encoding="utf-8"
        )
        print(report)
        step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if step_summary:
            with open(step_summary, "a", encoding="utf-8") as handle:
                handle.write(
                    "### Verified 3D contribution depth field\n\n```json\n"
                    + report
                    + "```\n"
                )


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Contribution terrain processing failed; sensitive diagnostic details omitted"
        ) from None
