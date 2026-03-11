import argparse
import json
import math
import os


def esc(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def render_bar_chart(title, labels, values):
    width = 900
    height = 520
    left = 90
    bottom = 420
    top = 90
    chart_width = 720
    chart_height = 280
    max_value = max(values) if values else 1
    if max_value <= 0:
        max_value = 1
    bar_gap = 18
    bar_width = max(24, int((chart_width - bar_gap * (len(values) - 1)) / max(1, len(values))))
    elements = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fffdf8"/>',
        f'<text x="{width/2}" y="42" text-anchor="middle" font-size="26" font-family="Georgia" fill="#1d1d1f">{esc(title)}</text>',
        f'<line x1="{left}" y1="{bottom}" x2="{left + chart_width}" y2="{bottom}" stroke="#444" stroke-width="2"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#444" stroke-width="2"/>',
    ]
    for idx, (label, value) in enumerate(zip(labels, values)):
        bar_height = 0 if value <= 0 else (value / max_value) * chart_height
        x = left + idx * (bar_width + bar_gap)
        y = bottom - bar_height
        color = ["#1f6feb", "#f97316", "#16a34a", "#9333ea", "#e11d48", "#0f766e"][idx % 6]
        elements.append(f'<rect x="{x}" y="{y}" width="{bar_width}" height="{bar_height}" rx="6" fill="{color}"/>')
        elements.append(f'<text x="{x + bar_width/2}" y="{bottom + 24}" text-anchor="middle" font-size="13" font-family="Arial" fill="#333">{esc(label)}</text>')
        elements.append(f'<text x="{x + bar_width/2}" y="{y - 10}" text-anchor="middle" font-size="13" font-family="Arial" fill="#222">{value:g}</text>')
    return wrap_svg(width, height, elements)


def render_line_chart(title, labels, values):
    width = 900
    height = 520
    left = 90
    bottom = 420
    top = 100
    chart_width = 720
    chart_height = 280
    max_value = max(values) if values else 1
    if max_value <= 0:
        max_value = 1
    min_value = min(values) if values else 0
    spread = max_value - min_value or 1
    step = chart_width / max(1, len(values) - 1)
    points = []
    elements = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#f9fffb"/>',
        f'<text x="{width/2}" y="42" text-anchor="middle" font-size="26" font-family="Georgia" fill="#1d1d1f">{esc(title)}</text>',
        f'<line x1="{left}" y1="{bottom}" x2="{left + chart_width}" y2="{bottom}" stroke="#444" stroke-width="2"/>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{bottom}" stroke="#444" stroke-width="2"/>',
    ]
    for idx, (label, value) in enumerate(zip(labels, values)):
        x = left + idx * step
        y = bottom - ((value - min_value) / spread) * chart_height
        points.append(f"{x},{y}")
        elements.append(f'<circle cx="{x}" cy="{y}" r="5" fill="#059669"/>')
        elements.append(f'<text x="{x}" y="{bottom + 24}" text-anchor="middle" font-size="13" font-family="Arial" fill="#333">{esc(label)}</text>')
        elements.append(f'<text x="{x}" y="{y - 12}" text-anchor="middle" font-size="13" font-family="Arial" fill="#222">{value:g}</text>')
    if points:
        elements.append(f'<polyline fill="none" stroke="#059669" stroke-width="4" points="{" ".join(points)}"/>')
    return wrap_svg(width, height, elements)


def render_pie_chart(title, labels, values):
    width = 900
    height = 560
    cx = 280
    cy = 290
    radius = 140
    total = sum(v for v in values if v > 0)
    if total <= 0:
        total = 1
    colors = ["#1f6feb", "#f97316", "#16a34a", "#9333ea", "#e11d48", "#0f766e"]
    elements = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#fffdfa"/>',
        f'<text x="{width/2}" y="42" text-anchor="middle" font-size="26" font-family="Georgia" fill="#1d1d1f">{esc(title)}</text>',
    ]
    start = 0.0
    for idx, (label, value) in enumerate(zip(labels, values)):
        if value <= 0:
            continue
        angle = (value / total) * math.tau
        end = start + angle
        x1 = cx + radius * math.cos(start)
        y1 = cy + radius * math.sin(start)
        x2 = cx + radius * math.cos(end)
        y2 = cy + radius * math.sin(end)
        large_arc = 1 if angle > math.pi else 0
        color = colors[idx % len(colors)]
        path = (
            f'M {cx},{cy} L {x1:.2f},{y1:.2f} '
            f'A {radius},{radius} 0 {large_arc},1 {x2:.2f},{y2:.2f} Z'
        )
        elements.append(f'<path d="{path}" fill="{color}" stroke="#ffffff" stroke-width="2"/>')
        start = end

    legend_x = 520
    legend_y = 170
    for idx, (label, value) in enumerate(zip(labels, values)):
        color = colors[idx % len(colors)]
        pct = (value / total) * 100 if total else 0
        y = legend_y + idx * 38
        elements.append(f'<rect x="{legend_x}" y="{y - 14}" width="20" height="20" fill="{color}" rx="4"/>')
        elements.append(
            f'<text x="{legend_x + 32}" y="{y}" font-size="15" font-family="Arial" fill="#222">'
            f'{esc(label)} - {value:g} ({pct:.1f}%)</text>'
        )
    return wrap_svg(width, height, elements)


def wrap_svg(width, height, elements):
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        + "".join(elements)
        + "</svg>"
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chart-type", required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--labels-json", required=True)
    parser.add_argument("--values-json", required=True)
    parser.add_argument("--output-path", required=True)
    args = parser.parse_args()

    labels = json.loads(args.labels_json)
    values = [float(v) for v in json.loads(args.values_json)]
    if len(labels) != len(values):
        raise ValueError("labels and values length mismatch")

    chart_type = args.chart_type.lower().strip()
    if chart_type == "bar":
        svg = render_bar_chart(args.title, labels, values)
    elif chart_type == "line":
        svg = render_line_chart(args.title, labels, values)
    elif chart_type == "pie":
        svg = render_pie_chart(args.title, labels, values)
    else:
        raise ValueError(f"unsupported chart type: {chart_type}")

    output_path = args.output_path
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(svg)
    print(output_path)


if __name__ == "__main__":
    main()
