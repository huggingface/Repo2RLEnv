"""Private, server-rendered dashboard. All names come from the wire vocabulary."""

from collections import Counter
from datetime import date, timedelta
from html import escape

from repo2rlenv.usage.schema import FIELDS, PIPELINES

_LABELS = {
    "zero": "0%",
    "under_25": "Above 0%, below 25%",
    "25_to_49": "25% to under 50%",
    "50_to_74": "50% to under 75%",
    "75_to_99": "75% to under 100%",
    "all": "100%",
}

_STYLES = """
:root{color-scheme:light;--ink:#172e34;--sub:#50676b;--line:#dbe5e3;--teal:#087668}
*{box-sizing:border-box}body{margin:0;background:#f6f8f7;color:var(--ink);font:15px/1.5 system-ui}
main{max-width:1020px;padding:32px 20px 64px;margin:auto}
header,nav,.row{display:flex;align-items:center;justify-content:space-between;gap:12px}
header{flex-wrap:wrap;margin-bottom:20px}nav{gap:4px}nav a{color:var(--ink);padding:6px 12px;text-decoration:none}
nav a[aria-current=true]{color:white;background:var(--ink);border-radius:8px}
h1{font-size:28px;letter-spacing:-1px;margin:3px 0}h2{font-size:16px;margin:0 0 14px}
p,small{margin:0;color:var(--sub)}small{font-size:12px}
section,article{background:white;border:1px solid var(--line);padding:18px;border-radius:12px;min-width:0}
section{margin:14px 0;overflow:auto}.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(218px,100%),1fr))}
strong{display:block;font-size:29px;letter-spacing:-1px;font-weight:600}
.row{margin-top:10px;font-size:14px}b,strong,td{font-variant-numeric:tabular-nums}
.bar{background:#eaf1ef;height:5px;margin:5px 0 0;border-radius:3px}
.bar i,.day{background:var(--teal);display:block;border-radius:3px}
.plot{display:flex;align-items:end;gap:clamp(1px,.3vw,5px);height:124px;border-bottom:1px solid var(--line);margin-bottom:6px}
.day{flex:1;max-width:100%;border-radius:3px 3px 0 0}.day:hover{background:var(--ink)}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:8px;text-align:right;white-space:nowrap}
td:first-child,th:first-child{text-align:left}th{font-weight:500;color:var(--sub)}
tr+tr,tbody{border-top:1px solid var(--line)}footer{margin:18px 0;color:var(--sub);font-size:13px}
"""


def render(days: dict[str, Counter], today: date, span: int) -> str:
    dates = [(today - timedelta(days=i)).isoformat() for i in reversed(range(span))]
    by_day = [days.get(day, Counter()) for day in dates]
    totals = sum(by_day, Counter())
    daily = [sum(day[f"interface/{value}"] for value in FIELDS["interface"]) for day in by_day]
    peak = max(daily) or 1
    links = "".join(
        f'<a href="?days={n}" aria-current="{str(n == span).lower()}">{n}d</a>' for n in (7, 30, 90)
    )
    plot = "".join(
        f'<span class="day" style="height:{100 * count / peak:.2f}%" title="{d} · {count:,}"></span>'
        for d, count in zip(dates, daily, strict=True)
    )
    emitted, empty = totals["outcome/emitted"], totals["outcome/empty"]
    observed = emitted + empty
    rate = f"{empty / observed:.1%}" if observed else "—"
    metrics = [
        ("Reports received", f"{sum(daily):,}", "All measured operations"),
        ("Runs with outputs", f"{emitted:,}", "Generation only"),
        ("Zero-output rate", rate, "Among returned generation reports"),
        (
            "Errors or nonzero exits",
            f"{totals['outcome/error'] + totals['outcome/nonzero']:,}",
            "Excludes cancellations",
        ),
    ]
    cards = "".join(
        f"<article>{k}<strong>{v}</strong><small>{label}</small></article>"
        for k, v, label in metrics
    )

    def distribution(field, title):
        values = [(value, totals[f"{field}/{value}"]) for value in FIELDS[field]]
        count = sum(n for value, n in values if value != "unknown")
        rows = "".join(
            f'<div class="row"><span>{escape(_LABELS.get(value, value.replace("_", " ")))}</span><b>{n:,}</b></div>'
            f'<div class="bar"><i style="width:{100 * n / count:.1f}%"></i></div>'
            for value, n in values
            if n and value != "unknown"
        )
        return f"<article><h2>{title}</h2>{rows or '<small>No reports</small>'}</article>"

    rows = []
    for op in sorted(FIELDS["operation"], key=lambda name: -totals[f"operation/{name}"]):
        n = totals[f"operation/{op}"]
        if not n:
            continue
        outcomes = [
            f"{totals[f'{op}/{v}']:,}" if op in PIPELINES else "—" for v in ("emitted", "empty")
        ]
        cells = [
            op,
            f"{n:,}",
            *outcomes,
            f"{totals[f'{op}/error'] + totals[f'{op}/nonzero']:,}",
            f"{totals[f'{op}/cancelled']:,}",
        ]
        rows.append("<tr>" + "".join(f"<td>{escape(v)}</td>" for v in cells) + "</tr>")
    panels = "".join(
        distribution(field, title)
        for field, title in [
            ("interface", "Entry point"),
            ("release", "Package version"),
            ("backend", "Selected backend"),
            ("compute", "Requested compute"),
            ("author", "Tasksmith author"),
            ("source", "Input type"),
            ("candidates", "Inputs per run"),
            ("outputs", "Outputs per run"),
            ("yield_band", "Outputs per input"),
            ("top_skip", "Top skip reason per run"),
            ("duration", "Time per operation"),
            ("python", "Python version"),
            ("platform", "Platform"),
        ]
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Repo2RLEnv · Usage</title><style>{_STYLES}</style>
<main><header><div><small>FINEENVS &nbsp; / &nbsp; MAINTAINERS</small>
<h1>Repo2RLEnv usage</h1><p>Opt-in reports · {dates[0]} – {dates[-1]} UTC</p></div>
<nav aria-label="Reporting period">{links}</nav></header>
<div class="grid">{cards}</div>
<section><h2>Daily reports</h2><div class="plot" role="img" aria-label="{escape(str(daily))}">{plot}</div>
<div class="row"><small>{dates[0]}</small><small>Peak {max(daily):,} per day</small><small>{dates[-1]}</small></div></section>
<section><h2>Pipeline and tool activity</h2><table><thead><tr><th>Operation</th><th>Reports</th>
<th>With outputs</th><th>Empty</th><th>Errors</th><th>Cancelled</th></tr></thead>
<tbody>{"".join(rows) or '<tr><td colspan="6">Waiting for the first opt-in report.</td></tr>'}</tbody></table></section>
<div class="grid">{panels}</div><footer>Each report describes one returned or interrupted operation.
Retries and resumes may contribute additional reports. Counts can be incomplete or spoofed.
Outputs do not establish task quality. Distributions omit unknown values.
No user or repository identifiers are collected by the application.</footer></main></html>"""
