---
name: svg-chart
description: Generate simple SVG charts from structured labels and numeric values. Use this when the report needs bar, line, or pie charts to visualize market size, growth, revenue mix, milestone progress, or any compact quantitative comparison.
tags: [chart, svg, visualization, report]
tools: [python, filesystem]
version: 1.0.0
enabled: true
---

# SVG Chart Rendering

Use this skill when you already have structured numeric data and need a lightweight chart artifact for the final report.

## Available Action

- `render_chart`: render a bar, line, or pie chart into an SVG file

## Input Rules

- `labels_json` must be a JSON string array
- `values_json` must be a JSON string array of numbers
- output should point to a path under `static/generated/charts/...` so the final report can embed it via `/static/generated/charts/...`

## Recommended Usage

1. Decide whether a chart actually clarifies the point
2. Keep the number of categories small and readable
3. Use captions that explain why the chart matters
