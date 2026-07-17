from . import bp
from ..extensions import db
from ..models import Tags, OnionData, SystemLog, OnionSample
from pathlib import Path
from sqlalchemy import select, func, desc, and_, union_all, literal, between, case
import datetime as dt
import logging, requests
from werkzeug.exceptions import BadRequest
from flask import jsonify, request, Response, json, send_file
from sqlalchemy.exc import IntegrityError
import io
import csv
import math
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4, landscape
from reportlab.graphics.shapes import Drawing, String, Rect
from reportlab.graphics.charts.piecharts import Pie
from reportlab.graphics.charts.legends import Legend
from reportlab.graphics.charts.barcharts import VerticalBarChart
from reportlab.graphics import renderPDF
from reportlab.lib import colors
from reportlab.graphics.charts.lineplots import ScatterPlot, LinePlot
from reportlab.graphics.widgets.markers import makeMarker
from reportlab.lib import colors
from reportlab.platypus import Table, TableStyle, Paragraph
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from collections import Counter, defaultdict
import math, random
import reportlab

import os, numpy as np, joblib

CONST_PATH = Path(__file__).with_name("onion_lr_constants.json")
const = json.loads(CONST_PATH.read_text())
STANDARDIZE = bool(const.get("standardize", False))
MU = const.get("means", {})
SIG = const.get("stds", {})
B0 = float(const["intercept"])
B = {k: float(v) for k, v in const["betas"].items()}
LOGIT_CLASS = const.get("logit_class", "Control")
THRESHOLD = float(const["threshold"])
CLIP = float(const.get("clip_logit", 0))
FEATURES = tuple(B.keys())

with open(Path(__file__).with_name("onion_lda.json")) as f:
    MODEL = json.load(f)

FNAMES = MODEL["feature_names"]
MEAN = np.array(MODEL["means"], dtype=float)
STD = np.array(MODEL["stds"], dtype=float)
W = np.array(MODEL["coef"], dtype=float)
B_LDA = float(MODEL["intercept"])

THRESHOLD_LDA = 0.1832837296384358


def spoil_decision_lda(xfeat: dict):
    try:
        x = np.array([float(xfeat[k]) for k in FNAMES], dtype=float)
    except KeyError as e:
        missing = list(set(FNAMES) - set(xfeat.keys()))
        raise ValueError(f"Missing feature(s): {missing}") from e

    x_std = (x - MEAN) / STD

    logit = float(x_std @ W + B_LDA)
    if logit >= 0:
        z = math.exp(-logit)
        p1 = 1.0 / (1.0 + z)
    else:
        z = math.exp(logit)
        p1 = z / (1.0 + z)

    return (p1 >= THRESHOLD_LDA), p1


_palette = [
    colors.HexColor("#4e79a7"),  # mq135
    colors.HexColor("#f28e2b"),  # mq136
    colors.HexColor("#59a14f"),  # mq137
    colors.HexColor("#e15759"),  # mq138
]

_TAG_PALETTE = [
    colors.HexColor("#4e79a7"),
    colors.HexColor("#f28e2b"),
    colors.HexColor("#59a14f"),
    colors.HexColor("#e15759"),
    colors.HexColor("#76b7b2"),
    colors.HexColor("#b07aa1"),
    colors.HexColor("#edc948"),
    colors.HexColor("#ff9da7"),
]


_SENSOR_ORDER = ["mq135", "mq136", "mq137", "mq138"]
_SENSOR_LABEL = {"mq135": "MQ135", "mq136": "MQ136", "mq137": "MQ137", "mq138": "MQ138"}
_SENSOR_COLORS = {
    "mq135": colors.HexColor("#4e79a7"),
    "mq136": colors.HexColor("#f28e2b"),
    "mq137": colors.HexColor("#59a14f"),
    "mq138": colors.HexColor("#e15759"),
}


def _axis_auto_grouped(lp: LinePlot, data_rows, pad_frac=0.05):
    # data_rows: list of series, each series is [(x,y), ...]
    xs = [x for row in data_rows for (x, _) in row if row]
    ys = [y for row in data_rows for (_, y) in row if row]
    if not xs:
        xs = [0, 1]
    if not ys:
        ys = [0, 1]

    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)

    if xmin == xmax:
        xmin -= 1
        xmax += 1
    if ymin == ymax:
        ymin -= 0.5
        ymax += 0.5

    # add padding but keep >= 0 if you prefer non-negative range
    xpad = (xmax - xmin) * pad_frac
    ypad = (ymax - ymin) * pad_frac

    lp.xValueAxis.valueMin = xmin - xpad
    lp.xValueAxis.valueMax = xmax + xpad
    lp.yValueAxis.valueMin = max(0.0, ymin - ypad)
    lp.yValueAxis.valueMax = ymax + ypad


def make_sensor_multitag(
    sensor: str, series_by_tag: dict, width=520, height=200
) -> Drawing:
    W, H = width, height
    d = Drawing(W, H)
    d.add(
        String(
            W / 2,
            H - 14,
            f"{_SENSOR_LABEL[sensor]} — Avg Corrected AUC vs Index",
            fontName="Helvetica-Bold",
            fontSize=10,
            textAnchor="middle",
        )
    )

    lp = LinePlot()
    lp.x = 50
    lp.y = 30
    lp.width = W - 80
    lp.height = H - 70
    lp.joinedLines = 1

    tags = sorted(series_by_tag.keys())
    lp.data = [series_by_tag[t] for t in tags]

    for i, _ in enumerate(tags):
        col = _TAG_PALETTE[i % len(_TAG_PALETTE)]
        lp.lines[i].strokeColor = col
        lp.lines[i].strokeWidth = 1.4
        lp.lines[i].symbol = makeMarker("Circle")
        lp.lines[i].symbol.size = 2.2
        lp.lines[i].symbol.fillColor = col

    lp.xValueAxis.labels.fontSize = 7.5
    lp.yValueAxis.labels.fontSize = 7.5
    lp.xValueAxis.labelTextFormat = "%d"  # n index
    lp.yValueAxis.labelTextFormat = "%0.2f"

    _axis_auto_grouped(lp, lp.data)

    d.add(lp)

    leg = Legend()
    leg.fontName = "Helvetica"
    leg.fontSize = 8
    leg.dx = 8
    leg.dy = 8
    leg.dxTextSpace = 4
    leg.columnMaximum = 20  # single column; increase for wrapping
    leg.alignment = "left"
    leg.x = lp.x + lp.width + 6
    leg.y = lp.y + lp.height - 10
    leg.boxAnchor = "nw"
    leg.colorNamePairs = [(lp.lines[i].strokeColor, tags[i]) for i in range(len(tags))]
    d.add(leg)

    d.add(String(lp.x + lp.width / 2, 12, "Index (n)", fontSize=8, textAnchor="middle"))
    return d


def make_page_onecol_all_sensors(
    profiles: dict, width=520, height_per_chart=220
) -> list[Drawing]:
    series_by_tag_by_sensor = {s: {} for s in _SENSOR_ORDER}
    for tag, sdict in profiles.items():
        for s in _SENSOR_ORDER:
            series_by_tag_by_sensor[s][tag] = sdict.get(s, [])

    total_h = 4 * height_per_chart + 3 * 16 + 30  # 16px gaps + top title
    colW = width
    D = Drawing(colW, total_h)

    D.add(
        String(
            colW / 2,
            total_h - 18,
            "All Tags — Avg Corrected AUC vs Index (by Sensor)",
            fontName="Helvetica-Bold",
            fontSize=12,
            textAnchor="middle",
        )
    )

    y = total_h - 30
    gap = 16
    for sensor in _SENSOR_ORDER:
        chart = make_sensor_multitag(
            sensor, series_by_tag_by_sensor[sensor], width=colW, height=height_per_chart
        )
        y -= height_per_chart
        D.add(chart, name=f"{sensor}_chart")
        # shift chart into position
        D.contents[-1].translate(0, y)
        y -= gap

    return [D]


def axis_zoom_no_log(
    lp,
    data,
    min_y_span=0.002,  # minimum vertical span to guarantee visibility
    pad_frac=0.15,  # padding around min/max
    n_ticks=6,  # tick count
    y_fmt="%.6f",  # precision on labels
    floor_zero=False,
):  # keep False to zoom above 0
    xs = [x for row in data for (x, _) in row]
    ys = [y for row in data for (_, y) in row]
    if not xs or not ys:
        return

    x_min, x_max = min(xs), max(xs)
    if x_min == x_max:
        x_min, x_max = x_min - 0.5, x_max + 0.5
    lp.xValueAxis.valueMin, lp.xValueAxis.valueMax = x_min, x_max
    lp.xValueAxis.rangeRound = "none"

    y_min, y_max = min(ys), max(ys)
    span = y_max - y_min
    if span < min_y_span:
        c = 0.5 * (y_min + y_max)
        half = 0.5 * min_y_span
        y_min, y_max = c - half, c + half
    else:
        pad = span * pad_frac
        y_min, y_max = y_min - pad, y_max + pad

    if floor_zero:
        y_min = max(0.0, y_min)

    # small epsilon so max tick shows
    y_max += max(1e-9, 1e-6 * max(1.0, y_max))

    lp.yValueAxis.valueMin = y_min
    lp.yValueAxis.valueMax = y_max
    lp.yValueAxis.rangeRound = "none"
    lp.yValueAxis.avoidBoundFrac = 0

    step = (y_max - y_min) / float(n_ticks)
    lp.yValueAxis.valueSteps = [y_min + i * step for i in range(n_ticks + 1)]
    lp.yValueAxis.valueStep = None
    lp.yValueAxis.labelTextFormat = y_fmt


def make_tag_quadlines(
    tag_name: str, series_by_sensor: dict, width=520, height=900
) -> Drawing:
    W, H = width, height
    d = Drawing(W, H)
    d.add(
        String(
            W / 2,
            H - 10,
            f"{tag_name} — Avg Corrected AUC vs Index (Over 160 Seconds/Data)",
            fontName="Helvetica-Bold",
            fontSize=13,
            textAnchor="middle",
        )
    )

    # layout: 4 rows
    pad = 14
    title_h = 26
    cell_h = (H - title_h - pad * 5) / 4.0
    left_margin = 58  # bigger so Y axis + labels are visible
    right_margin = 24
    bottom_margin_for_axis_labels = 22

    boxes = []
    y_top = H - title_h - pad
    for sensor in _SENSOR_ORDER:
        x = left_margin
        y = y_top - cell_h
        cw = W - left_margin - right_margin
        ch = cell_h
        boxes.append((x, y, cw, ch, sensor))
        y_top = y - pad

    for x, y, cw, ch, sensor in boxes:
        # panel title
        d.add(
            String(
                x + cw / 2,
                y + ch + 10,
                _SENSOR_LABEL[sensor],
                fontName="Helvetica-Bold",
                fontSize=10,
                textAnchor="middle",
            )
        )

        lp = LinePlot()
        lp.x = x
        lp.y = y + bottom_margin_for_axis_labels
        lp.width = cw
        lp.height = ch - bottom_margin_for_axis_labels - 12
        lp.joinedLines = 1

        row = series_by_sensor.get(sensor, [])
        lp.data = [row]
        axis_zoom_no_log(
            lp,
            lp.data,
            min_y_span=0.002,
            pad_frac=0.15,
            n_ticks=6,
            y_fmt="%.6f",
            floor_zero=False,
        )

        # style line + markers
        color = _SENSOR_COLORS[sensor]
        lp.lines[0].strokeColor = color
        lp.lines[0].strokeWidth = 1.6
        lp.lines[0].symbol = makeMarker("Circle")
        lp.lines[0].symbol.size = 2.2
        lp.lines[0].symbol.fillColor = color

        # axis label text sizes
        lp.xValueAxis.labels.fontSize = 7.5
        lp.yValueAxis.labels.fontSize = 7.5

        d.add(lp)

        # axis titles
        d.add(
            String(
                x + cw / 2,
                y + 6,
                "Index (n)",
                fontName="Helvetica",
                fontSize=8,
                textAnchor="middle",
            )
        )

    return d


def _logit(xfeat: dict) -> float:
    vals = []
    for k in FEATURES:  # FEATURES defined below from JSON betas
        xk = xfeat.get(k)
        if STANDARDIZE:
            if xk is None:
                zk = 0.0  # assume mean → z=0
            else:
                mu = float(MU[k])
                sig = float(SIG[k]) if float(SIG[k]) != 0 else 1.0
                zk = (float(xk) - mu) / sig
            vals.append(B[k] * zk)
        else:
            vals.append(B[k] * float(xk if xk is not None else 0.0))
    s = B0 + sum(vals)
    if CLIP and CLIP > 0:
        s = max(-CLIP, min(CLIP, s))
    return s


def spoil_prob(xfeat: dict) -> float:
    s = _logit(xfeat)
    p_control = 1.0 / (1.0 + math.exp(-s))
    return 1.0 - p_control if LOGIT_CLASS.lower() == "control" else p_control


def spoil_decision(xfeat: dict, threshold: float = THRESHOLD):
    p = spoil_prob(xfeat)
    return (p >= threshold), p


def spoil_prob_raw(a135, a136, a137, a138):
    z = (
        B0
        + B["mq135"] * a135
        + B["mq136"] * a136
        + B["mq137"] * a137
        + B["mq138"] * a138
    )
    return 1.0 / (1.0 + math.exp(-z))


def _predict_spoilage_raw(a135, a136, a137, a138):
    if None in (a135, a136, a137, a138):
        return None, None
    p = spoil_prob_raw(a135, a136, a137, a138)
    print(p)
    print(THRESHOLD)
    return p, p >= THRESHOLD


def _parse_iso_maybe(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(s)
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def _to_int_list(vals) -> list[int]:
    out = []
    for v in vals or []:
        try:
            out.append(int(v))
        except Exception:
            pass
    return out


def _percentile(vals, pct):
    if not vals:
        return None
    v = sorted(vals)
    i = int(round((pct / 100.0) * (len(v) - 1)))
    return v[i]


def _aggregate_by_tag(items, sensor_key: str):
    accum = {}
    for it in items:
        tag = it.get("tagName") or f"Tag {it.get('tagId')}"
        val = it.get(sensor_key)
        if val is None:
            continue
        try:
            v = float(val)
        except Exception:
            continue
        s = accum.setdefault(tag, {"sum": 0.0, "n": 0})
        s["sum"] += v
        s["n"] += 1

    if not accum:
        return ["No Data"], [0.0], [0]

    # sort tags for stable order
    tags = sorted(accum.keys())
    means = [(accum[t]["sum"] / accum[t]["n"]) if accum[t]["n"] else 0.0 for t in tags]
    counts = [accum[t]["n"] for t in tags]
    return tags, means, counts


def remap_profiles_by_sensor(tag_profiles):
    sensors = ["mq135", "mq136", "mq137", "mq138"]
    out = {s: {} for s in sensors}
    for tag, sdict in tag_profiles.items():
        for s in sensors:
            if s in sdict and sdict[s]:
                out[s][tag] = sdict[s]
    return out


def fetch_tag_sensor_profiles(
    n_start=1, n_end=160, from_dt=None, to_dt=None, tag_ids=None, corrected=True
):
    """Return dict[tag_name][sensor] -> list[(n, avg_val)] for n_start..n_end."""
    OD = OnionData

    # ---- base subset with optional filters (date, tags) ---------------------
    base = select(
        OD.sample_id,
        OD.onion_data_id,
        OD.tag_id,
        OD.sent_at,
        OD.mq135.label("mq135"),
        OD.mq136.label("mq136"),
        OD.mq137.label("mq137"),
        OD.mq138.label("mq138"),
    )
    if from_dt:
        base = base.where(OD.sent_at >= from_dt)
    if to_dt:
        base = base.where(OD.sent_at <= to_dt)
    if tag_ids:
        base = base.where(OD.tag_id.in_(tag_ids))
    base = base.cte("base")

    # ---- stack into long form: (sample_id, onion_data_id, tag_id, sensor, mq)
    mq_long = union_all(
        select(
            base.c.sample_id,
            base.c.onion_data_id,
            base.c.tag_id,
            literal("mq135").label("sensor"),
            base.c.mq135.label("mq"),
        ),
        select(
            base.c.sample_id,
            base.c.onion_data_id,
            base.c.tag_id,
            literal("mq136").label("sensor"),
            base.c.mq136.label("mq"),
        ),
        select(
            base.c.sample_id,
            base.c.onion_data_id,
            base.c.tag_id,
            literal("mq137").label("sensor"),
            base.c.mq137.label("mq"),
        ),
        select(
            base.c.sample_id,
            base.c.onion_data_id,
            base.c.tag_id,
            literal("mq138").label("sensor"),
            base.c.mq138.label("mq"),
        ),
    ).cte("mq_long")

    # index each sensor stream within each sample
    rn = func.row_number().over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )
    numbered = select(
        mq_long.c.sample_id,
        mq_long.c.tag_id,
        mq_long.c.sensor,
        mq_long.c.onion_data_id,
        mq_long.c.mq,
        rn.label("rn"),
    ).cte("numbered")

    # optional baseline (first 20 pts) for "corrected" values
    baseline = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.avg(numbered.c.mq).label("mq_base"),
        )
        .where(numbered.c.rn <= 20)
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("baseline")

    val_expr = (
        func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
        if corrected
        else numbered.c.mq
    )

    # ---- average across samples: group by (tag, sensor, rn)
    profile = (
        select(
            numbered.c.tag_id.label("tag_id"),
            numbered.c.sensor.label("sensor"),
            numbered.c.rn.label("n"),
            func.avg(val_expr).label("avg_val"),
            func.count().label("n_samples"),
        )
        .select_from(
            numbered.join(
                baseline,
                and_(
                    baseline.c.sample_id == numbered.c.sample_id,
                    baseline.c.sensor == numbered.c.sensor,
                ),
            )
        )
        .where(between(numbered.c.rn, n_start, n_end))
        .group_by(numbered.c.tag_id, numbered.c.sensor, numbered.c.rn)
        .order_by(numbered.c.tag_id, numbered.c.sensor, numbered.c.rn)
    ).cte("profile")

    # attach tag names
    rows = (
        db.session.query(
            Tags.name.label("tag_name"),
            profile.c.sensor,
            profile.c.n,
            profile.c.avg_val,
            profile.c.n_samples,
        )
        .join(Tags, Tags.tag_id == profile.c.tag_id)
        .order_by(Tags.name, profile.c.sensor, profile.c.n)
        .all()
    )

    # build dict[tag][sensor] -> list[(n, avg_val)]
    out = defaultdict(lambda: defaultdict(list))
    for r in rows:
        out[r.tag_name][r.sensor].append((int(r.n), float(r.avg_val or 0.0)))
    return out


def sensor_bar_chart(title: str, tags, values, counts, width=250, height=220):
    """One bar chart per sensor; categories = tags; value = avg corrected AUC."""
    W, H = width, height
    d = Drawing(W, H)
    d.add(Rect(0, 0, W, H, fillColor=None, strokeColor=None))
    d.add(
        String(
            W / 2,
            H - 14,
            title,
            fontName="Helvetica-Bold",
            fontSize=10,
            textAnchor="middle",
        )
    )

    bc = VerticalBarChart()
    bc.x = 50
    bc.y = 40
    bc.width = W - 90
    bc.height = H - 90

    # Data: one series (avg corrected AUC)
    bc.data = [values]
    bc.categoryAxis.categoryNames = tags

    # Axis ranges with a little headroom
    vmax = max(values) if values else 0.0
    if vmax <= 0:
        bc.valueAxis.valueMin = 0
        bc.valueAxis.valueMax = 1
        bc.valueAxis.valueStep = 0.25
    else:
        pad = vmax * 0.10
        bc.valueAxis.valueMin = 0
        bc.valueAxis.valueMax = vmax + pad
        # pick a sensible step (4–6 ticks)
        bc.valueAxis.valueStep = max((bc.valueAxis.valueMax) / 5.0, 1.0)

    # Styling
    bc.bars[0].fillColor = colors.HexColor("#4e79a7")
    bc.strokeColor = colors.black

    # Category labels (rotate for many tags)
    bc.categoryAxis.labels.angle = 10
    bc.categoryAxis.labels.textAnchor = "start"
    bc.categoryAxis.labels.fontSize = 7
    bc.categoryAxis.labels.dy = -8

    # Tiny caption with sample counts per tag (kept simple to avoid per-bar overlays)
    d.add(bc)
    return d


def sensor_scatter(
    title: str,
    x_vals,
    y_probs,
    spoiled_flags,
    width=250,
    height=200,
    logx=True,  # log1p on X to compress large AUCs
    y_mode="logit",  # "prob" or "logit"
    x_clip_pct=99.0,  # clip X to this percentile
    jitter=0.0,  # vertical jitter (in y-units after transform)
    marker_size=2.2,
) -> Drawing:
    W, H = width, height
    d = Drawing(W, H)
    d.add(Rect(0, 0, W, H, fillColor=None, strokeColor=None))
    d.add(
        String(
            W / 2,
            H - 14,
            title,
            fontName="Helvetica-Bold",
            fontSize=10,
            textAnchor="middle",
        )
    )

    # ---- prepare data ----
    # X transform
    xx_raw = [max(0.0, (v or 0.0)) for v in x_vals]
    xx = [math.log1p(v) for v in xx_raw] if logx else xx_raw

    # clip X to reduce extreme tail
    xmax_clip = _percentile([v for v in xx if v > 0], x_clip_pct) or (
        max(xx) if xx else 1.0
    )
    xx = [min(v, xmax_clip) for v in xx]
    yy = [max(0.0, min(1.0, float(p or 0.0))) for p in y_probs]

    if yy:
        base_min = min(yy)
        base_max = max(yy)
        span = max(1e-6, base_max - base_min)

        # absolute padding: at least 0.02, else 5% of span
        pad = max(0.02, 0.05 * span)

        # let the axis breathe a bit past 0..1 (cap to [-0.05, 1.05])
        y_min = max(-0.05, base_min - pad)
        y_max = min(1.05, base_max + pad)

        # if all probs (nearly) the same, give a default span
        if (y_max - y_min) < 0.1:
            mid = 0.5 * (base_min + base_max)
            y_min = max(-0.05, mid - 0.05)
            y_max = min(1.05, mid + 0.05)
    else:
        y_min, y_max = -0.05, 1.05

    # choose a reasonable tick step from the span
    span = max(1e-6, y_max - y_min)
    y_step = max(0.05, round(span / 4.0, 2))

    # jitter (mainly helps when probs pile at 0 or 1)
    if jitter and jitter > 0:
        yy = [v + (random.random() - 0.5) * 2 * jitter for v in yy]

    # split series
    good = [(a, b) for a, b, s in zip(xx, yy, spoiled_flags) if not s]
    bad = [(a, b) for a, b, s in zip(xx, yy, spoiled_flags) if s]

    sp = ScatterPlot()  # subclass of LinePlot
    sp.x, sp.y = 40, 28
    sp.width, sp.height = W - 60, H - 56

    # axes
    # X range from 0 to (clipped) max
    x_all = [p[0] for p in good] + [p[0] for p in bad]
    xmax = max(x_all) if x_all else 1.0
    sp.xValueAxis.valueMin = 0
    sp.xValueAxis.valueMax = xmax if xmax > 0 else 1.0
    sp.xValueAxis.valueStep = max(0.5, sp.xValueAxis.valueMax / 4.0)

    sp.yValueAxis.valueMin = y_min
    sp.yValueAxis.valueMax = y_max
    sp.yValueAxis.valueStep = y_step

    sp.data = [good, bad]
    sp.lineLabelFormat = None

    # style: markers only
    # Good
    sp.lines[0].strokeColor = None
    sp.lines[0].symbol = makeMarker("Circle")
    sp.lines[0].symbol.size = marker_size
    sp.lines[0].symbol.fillColor = colors.HexColor("#4e79a7")
    sp.lines[0].symbol.strokeColor = None
    # Spoiled
    sp.lines[1].strokeColor = None
    sp.lines[1].symbol = makeMarker("Square")
    sp.lines[1].symbol.size = marker_size
    sp.lines[1].symbol.fillColor = colors.HexColor("#e15759")
    sp.lines[1].symbol.strokeColor = None

    sp.yLabel = "Spoilage Probability"
    sp.xLabel = "Area Under The Curve (Corrected Sensor Response)"

    d.add(sp)

    d.add(
        Rect(
            W - 90,
            H - 100,
            8,
            8,
            fillColor=colors.HexColor("#4e79a7"),
            strokeColor=None,
        )
    )
    d.add(String(W - 78, H - 98, "Healthy", fontSize=8))
    d.add(
        Rect(
            W - 90,
            H - 120,
            8,
            8,
            fillColor=colors.HexColor("#e15759"),
            strokeColor=None,
        )
    )
    d.add(String(W - 78, H - 118, "Unhealthy", fontSize=8))
    return d


def list_items(from_str: str | None, to_str: str | None, tag_ids_in) -> list[dict]:
    OD = OnionData

    start_dt = _parse_iso_maybe(from_str)  # UTC or None
    end_dt = _parse_iso_maybe(to_str)  # UTC or None
    tag_ids = _to_int_list(tag_ids_in)  # [] means "all"

    mq_long = union_all(
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq135").label("sensor"),
            OD.mq135.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq136").label("sensor"),
            OD.mq136.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq137").label("sensor"),
            OD.mq137.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq138").label("sensor"),
            OD.mq138.label("mq"),
        ),
    ).cte("mq_long")

    rn = func.row_number().over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )
    next_value = func.lead(mq_long.c.mq).over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    numbered = select(
        mq_long.c.sample_id,
        mq_long.c.sensor,
        mq_long.c.onion_data_id,
        mq_long.c.mq,
        rn.label("rn"),
        next_value.label("next_value"),
    ).cte("numbered")

    part_numbered = [numbered.c.sample_id, numbered.c.sensor]

    value50 = func.max(case((numbered.c.rn == 50, numbered.c.mq), else_=None)).over(
        partition_by=part_numbered
    )

    after50 = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            numbered.c.rn,
            numbered.c.mq,
            value50.label("value50"),
        ).where(numbered.c.rn >= 50)
    ).cte("after50")

    part_after = [after50.c.sample_id, after50.c.sensor]

    ranked = (
        select(
            after50.c.sample_id,
            after50.c.sensor,
            after50.c.rn,
            after50.c.mq,
            after50.c.value50,
            func.dense_rank()
            .over(partition_by=part_after, order_by=desc(after50.c.mq))
            .label("rank_desc"),
        )
    ).cte("ranked")

    part_ranked = [ranked.c.sample_id, ranked.c.sensor]

    rn_at_max = func.min(case((ranked.c.rank_desc == 1, ranked.c.rn), else_=None)).over(
        partition_by=part_ranked
    )

    max_after50 = func.max(ranked.c.mq).over(partition_by=part_ranked)
    t_steps = rn_at_max - 50

    slope_win = (max_after50 - ranked.c.value50) / func.nullif(t_steps, 0)
    rel_resp_win = (max_after50 - ranked.c.value50) / func.nullif(ranked.c.value50, 0)

    features_w = (
        select(
            ranked.c.sample_id,
            ranked.c.sensor,
            slope_win.label("slope"),
            rel_resp_win.label("relative_response"),
        ).select_from(ranked)
    ).cte("features_w")

    features = (
        select(
            features_w.c.sample_id,
            features_w.c.sensor,
            func.max(features_w.c.slope).label("slope"),
            func.max(features_w.c.relative_response).label("relative_response"),
        ).group_by(features_w.c.sample_id, features_w.c.sensor)
    ).cte("features")

    per_sample_feats = (
        select(
            features.c.sample_id.label("sample_id"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq135")
            .label("slope_mq135"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq136")
            .label("slope_mq136"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq137")
            .label("slope_mq137"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq138")
            .label("slope_mq138"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq135")
            .label("rel_mq135"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq136")
            .label("rel_mq136"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq137")
            .label("rel_mq137"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq138")
            .label("rel_mq138"),
        ).group_by(features.c.sample_id)
    ).cte("per_sample_feats")

    sensor_area_raw = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((numbered.c.mq + numbered.c.next_value) / 2.0).label("area_raw"),
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_raw")

    per_sample_raw = (
        select(
            sensor_area_raw.c.sample_id.label("sample_id"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq135")
            .label("area_mq135"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq136")
            .label("area_mq136"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq137")
            .label("area_mq137"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq138")
            .label("area_mq138"),
        ).group_by(sensor_area_raw.c.sample_id)
    ).cte("per_sample_raw")

    baseline = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.avg(numbered.c.mq).label("mq_base"),
        )
        .where(numbered.c.rn <= 20)  # tweak N if desired
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("baseline")

    mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
    next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

    sensor_area_corr = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
        )
        .select_from(
            numbered.join(
                baseline,
                and_(
                    baseline.c.sample_id == numbered.c.sample_id,
                    baseline.c.sensor == numbered.c.sensor,
                ),
            )
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_corr")

    per_sample_corr = (
        select(
            sensor_area_corr.c.sample_id.label("sample_id"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq135")
            .label("area_mq135_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq136")
            .label("area_mq136_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq137")
            .label("area_mq137_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq138")
            .label("area_mq138_corr"),
        ).group_by(sensor_area_corr.c.sample_id)
    ).cte("per_sample_corr")

    areas = (
        select(
            func.coalesce(
                per_sample_raw.c.sample_id, per_sample_corr.c.sample_id
            ).label("sample_id"),
            per_sample_raw.c.area_mq135,
            per_sample_raw.c.area_mq136,
            per_sample_raw.c.area_mq137,
            per_sample_raw.c.area_mq138,
            per_sample_corr.c.area_mq135_corr,
            per_sample_corr.c.area_mq136_corr,
            per_sample_corr.c.area_mq137_corr,
            per_sample_corr.c.area_mq138_corr,
        ).select_from(
            per_sample_raw.outerjoin(
                per_sample_corr,
                per_sample_corr.c.sample_id == per_sample_raw.c.sample_id,
            )
        )
    ).cte("areas")

    q = (
        db.session.query(
            OD.sample_id.label("sample_id"),
            func.count().label("count"),
            func.min(OD.timestamp_ms).label("t_min"),
            func.max(OD.timestamp_ms).label("t_max"),
            func.min(OD.sent_at).label("sent_at"),
            areas.c.area_mq135.label("area_mq135"),
            areas.c.area_mq136.label("area_mq136"),
            areas.c.area_mq137.label("area_mq137"),
            areas.c.area_mq138.label("area_mq138"),
            areas.c.area_mq135_corr.label("area_mq135_corr"),
            areas.c.area_mq136_corr.label("area_mq136_corr"),
            areas.c.area_mq137_corr.label("area_mq137_corr"),
            areas.c.area_mq138_corr.label("area_mq138_corr"),
            per_sample_feats.c.slope_mq135.label("slope_mq135"),
            per_sample_feats.c.slope_mq136.label("slope_mq136"),
            per_sample_feats.c.slope_mq137.label("slope_mq137"),
            per_sample_feats.c.slope_mq138.label("slope_mq138"),
            per_sample_feats.c.rel_mq135.label("rel_mq135"),
            per_sample_feats.c.rel_mq136.label("rel_mq136"),
            per_sample_feats.c.rel_mq137.label("rel_mq137"),
            per_sample_feats.c.rel_mq138.label("rel_mq138"),
            Tags.name.label("tag_name"),
            Tags.tag_id.label("tag_id"),
        )
        .outerjoin(areas, areas.c.sample_id == OD.sample_id)
        .outerjoin(per_sample_feats, per_sample_feats.c.sample_id == OD.sample_id)
        .join(Tags, Tags.tag_id == OD.tag_id)
        .group_by(
            OD.sample_id,
            areas.c.area_mq135,
            areas.c.area_mq136,
            areas.c.area_mq137,
            areas.c.area_mq138,
            areas.c.area_mq135_corr,
            areas.c.area_mq136_corr,
            areas.c.area_mq137_corr,
            areas.c.area_mq138_corr,
            per_sample_feats.c.slope_mq135,
            per_sample_feats.c.slope_mq136,
            per_sample_feats.c.slope_mq137,
            per_sample_feats.c.slope_mq138,
            per_sample_feats.c.rel_mq135,
            per_sample_feats.c.rel_mq136,
            per_sample_feats.c.rel_mq137,
            per_sample_feats.c.rel_mq138,
            Tags.name,
            Tags.tag_id,
        )
        .order_by(desc(func.max(OD.sent_at)))
    )

    if start_dt and end_dt:
        q = q.filter(and_(OD.sent_at >= start_dt, OD.sent_at <= end_dt))
    elif start_dt:
        q = q.filter(OD.sent_at >= start_dt)
    elif end_dt:
        q = q.filter(OD.sent_at <= end_dt)

    if tag_ids:
        q = q.filter(Tags.tag_id.in_(tag_ids))

    def _as_float(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    items = []
    for r in q.all():
        t_min = int(r.t_min) if r.t_min is not None else None
        t_max = int(r.t_max) if r.t_max is not None else None
        started_at = (
            dt.datetime.fromtimestamp(t_min / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_min
            else None
        )
        ended_at = (
            dt.datetime.fromtimestamp(t_max / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_max
            else None
        )
        duration_sec = (
            ((t_max - t_min) / 1000.0)
            if (t_min is not None and t_max is not None)
            else None
        )
        sent_at = (
            r.sent_at.isoformat()
            if r.sent_at and r.sent_at.tzinfo
            else (
                dt.datetime.fromtimestamp(
                    r.sent_at.timestamp(), tz=dt.timezone.utc
                ).isoformat()
                if r.sent_at
                else None
            )
        )
        xfeat = {
            "mq135_corrected_auc": r.area_mq135_corr,
            "mq136_corrected_auc": r.area_mq136_corr,
            "mq137_corrected_auc": r.area_mq137_corr,
            "mq138_corrected_auc": r.area_mq138_corr,
        }

        spoiled, prob = spoil_decision_lda(xfeat)

        items.append(
            {
                "sampleId": r.sample_id,
                "count": int(r.count or 0),
                "startedAt": started_at,
                "endedAt": ended_at,
                "sentAt": sent_at,
                "durationSec": duration_sec,
                "areaMq135": _as_float(r.area_mq135),
                "areaMq136": _as_float(r.area_mq136),
                "areaMq137": _as_float(r.area_mq137),
                "areaMq138": _as_float(r.area_mq138),
                "areaMq135Corr": _as_float(r.area_mq135_corr),
                "areaMq136Corr": _as_float(r.area_mq136_corr),
                "areaMq137Corr": _as_float(r.area_mq137_corr),
                "areaMq138Corr": _as_float(r.area_mq138_corr),
                "slopeMq135": _as_float(r.slope_mq135),
                "slopeMq136": _as_float(r.slope_mq136),
                "slopeMq137": _as_float(r.slope_mq137),
                "slopeMq138": _as_float(r.slope_mq138),
                "relMq135": _as_float(r.rel_mq135),
                "relMq136": _as_float(r.rel_mq136),
                "relMq137": _as_float(r.rel_mq137),
                "relMq138": _as_float(r.rel_mq138),
                "tagName": r.tag_name,
                "tagId": r.tag_id,
                "spoilProb": prob,
                "spoiled": spoiled,
            }
        )
    return items


def pie_samples_per_tag(items, title="Samples per Tag", max_slices=8, W=300, H=150):
    print("Step 1")
    # count per tag
    names = [it.get("tagName") or "Unlabeled" for it in items]
    counts = Counter(n for n in names if n is not None)

    print("Step 2")
    # Fallback if no items
    if not counts:
        counts = Counter({"No Data": 1})

    print("Step 3")
    # collapse long tail
    pairs = sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    if len(pairs) > max_slices:
        top = pairs[: max_slices - 1]
        other = sum(c for _, c in pairs[max_slices - 1 :])
        pairs = top + [("Other", other)]

    labels_only = [k for k, _ in pairs]
    data = [int(v) for _, v in pairs]
    total = sum(data)

    print("Step 4")
    # Another fallback if somehow total is 0
    if total <= 0:
        labels_only, data, total = ["No Data"], [1], 1

    d = Drawing(W, H)
    d.add(
        String(
            W / 2,
            H + 10,
            f"{title} (Total: {total})",
            fontName="Helvetica-Bold",
            fontSize=12,
            textAnchor="middle",
        )
    )

    print("Step 4")
    pie = Pie()
    pie.x, pie.y = 90, 15
    pie.width, pie.height = 120, 120
    pie.data = data
    pie.labels = [f"{n} ({c}, {(c/total)*100:.1f}%)" for n, c in zip(labels_only, data)]
    pie.sideLabels = True
    pie.simpleLabels = False

    print("Step 5")

    palette = [
        colors.HexColor("#4e79a7"),
        colors.HexColor("#f28e2b"),
        colors.HexColor("#e15759"),
        colors.HexColor("#76b7b2"),
        colors.HexColor("#59a14f"),
        colors.HexColor("#edc948"),
        colors.HexColor("#b07aa1"),
        colors.HexColor("#ff9da7"),
    ]

    slices = pie.slices
    n = len(pie.data)
    for i in range(n):
        s = slices[i]
        s.strokeColor = colors.white
        s.strokeWidth = 0.5
        s.fillColor = palette[i % len(palette)]

    print("Step 6")

    lg = Legend()
    lg.fontName = "Helvetica"
    lg.fontSize = 8
    lg.alignment = "left"
    lg.dx = lg.dy = 8
    lg.dxTextSpace = 4
    lg.columnMaximum = 8
    lg.boxAnchor = "w"
    lg.x, lg.y = 370, 60
    lg.colorNamePairs = [
        (pie.slices[i].fillColor, pie.labels[i]) for i in range(len(pie.data))
    ]

    d.add(pie)
    d.add(lg)
    return d


from reportlab.graphics.shapes import Drawing, String
from reportlab.lib import colors
from reportlab.graphics.charts.barcharts import VerticalBarChart


def _nice_axis(max_val_pct: float, n_ticks: int = 5):
    import math

    if max_val_pct <= 0:
        return 1.0, 0.2
    raw_step = max_val_pct / n_ticks
    k = math.floor(math.log10(raw_step)) if raw_step > 0 else 0
    base = 10**k
    for m in (1, 2, 5, 10):
        step = m * base
        if step >= raw_step:
            break
    axis_max = step * n_ticks
    if max_val_pct > axis_max * 0.98:
        axis_max += step
    return min(100.0, axis_max), step


def _percent_label_format(step: float):
    # Use more decimals for small steps to avoid repeated labels
    if step >= 1:
        return "%.0f%%"
    elif step >= 0.1:
        return "%.1f%%"
    elif step >= 0.01:
        return "%.2f%%"
    else:
        return "%.3f%%"


def spoil_ave_by_tag_chart(
    items, width=250, height=150, top_n=10, title="Average Spoilage Rate by Tag"
):
    # ---- aggregate: per tag -> (total_samples, samples_with_prob, sum_of_probabilities)
    agg = {}
    for it in items:
        tag = it.get("tagName") or "Unknown"
        prob = it.get("spoilProb")
        tot, have, sprob = agg.get(tag, (0, 0, 0.0))
        tot += 1
        if prob is not None:
            have += 1
            sprob += float(prob)
        agg[tag] = (tot, have, sprob)

    if not agg:
        d = Drawing(width, height)
        d.add(
            String(
                width / 2,
                height / 2,
                "No data",
                fontName="Helvetica",
                fontSize=10,
                textAnchor="middle",
            )
        )
        return d

    rows = sorted(agg.items(), key=lambda kv: kv[1][0], reverse=True)
    if top_n and len(rows) > top_n:
        rows = rows[:top_n]

    tags = [name for name, _ in rows]
    rates_pct = [
        ((sprob / have) * 100.0) if have > 0 else 0.0 for _, (_, have, sprob) in rows
    ]

    # ---- chart
    d = Drawing(width, height)
    d.add(
        String(
            width / 2,
            height - 16,
            title,
            fontName="Helvetica-Bold",
            fontSize=10,
            textAnchor="middle",
        )
    )

    bc = VerticalBarChart()
    bc.x, bc.y = 50, 32
    bc.width, bc.height = width - 90, height - 70

    bc.data = [rates_pct]

    # dynamic axis
    max_rate = max(rates_pct) if rates_pct else 0.0
    axis_max, step = _nice_axis(max_rate, n_ticks=5)
    bc.valueAxis.valueMin = 0
    bc.valueAxis.valueMax = axis_max
    bc.valueAxis.valueStep = step
    bc.valueAxis.labelTextFormat = _percent_label_format(step)
    bc.valueAxis.visibleGrid = True
    bc.valueAxis.gridStrokeColor = colors.whitesmoke

    bc.categoryAxis.categoryNames = tags
    bc.categoryAxis.labels.angle = 30
    bc.categoryAxis.labels.boxAnchor = "ne"
    bc.categoryAxis.labels.fontSize = 7

    bc.strokeColor = colors.black
    bc.bars[0].fillColor = colors.HexColor("#4e79a7")
    bc.bars[0].strokeColor = None

    d.add(bc)
    return d


def spoil_rate_by_tag_chart(
    items, width=250, height=150, top_n=10, title="Percent of Spoiled Samples by Tag"
):
    # ---- aggregate
    agg = {}  # tag -> (total, spoiled)
    for it in items:
        tag = it.get("tagName") or "Unknown"
        tot, sp = agg.get(tag, (0, 0))
        agg[tag] = (tot + 1, sp + (1 if it.get("spoiled") else 0))

    if not agg:
        d = Drawing(width, height)
        d.add(
            String(
                width / 2,
                height / 2,
                "No data",
                fontName="Helvetica",
                fontSize=10,
                textAnchor="middle",
            )
        )
        return d

    rows = sorted(agg.items(), key=lambda kv: kv[1][0], reverse=True)
    if top_n and len(rows) > top_n:
        rows = rows[:top_n]

    tags = [name for name, _ in rows]
    rates_pct = [(sp / max(1, tot)) * 100.0 for _, (tot, sp) in rows]

    # ---- chart
    d = Drawing(width, height)
    d.add(
        String(
            width / 2,
            height - 16,
            title,
            fontName="Helvetica-Bold",
            fontSize=10,
            textAnchor="middle",
        )
    )

    bc = VerticalBarChart()
    bc.x, bc.y = 50, 32
    bc.width, bc.height = width - 90, height - 70

    bc.data = [rates_pct]

    # dynamic axis
    max_rate = max(rates_pct) if rates_pct else 0.0
    axis_max, step = _nice_axis(max_rate, n_ticks=5)
    bc.valueAxis.valueMin = 0
    bc.valueAxis.valueMax = axis_max
    bc.valueAxis.valueStep = step
    bc.valueAxis.labelTextFormat = _percent_label_format(step)
    bc.valueAxis.visibleGrid = True
    bc.valueAxis.gridStrokeColor = colors.whitesmoke

    bc.categoryAxis.categoryNames = tags
    bc.categoryAxis.labels.angle = 30
    bc.categoryAxis.labels.boxAnchor = "ne"
    bc.categoryAxis.labels.fontSize = 7

    bc.strokeColor = colors.black
    bc.bars[0].fillColor = colors.HexColor("#4e79a7")  # series color
    bc.bars[0].strokeColor = None

    d.add(bc)
    return d


_ps_left = ParagraphStyle(
    "left", fontName="Helvetica", fontSize=9, leading=11, alignment=TA_LEFT
)
_ps_right = ParagraphStyle(
    "right", fontName="Helvetica", fontSize=9, leading=11, alignment=TA_RIGHT
)


def _is_num(x):
    return isinstance(x, (int, float)) and x == x  # guards None/NaN


def _fmt(x, nd=3):
    return "-" if x is None else f"{x:.{nd}f}"


def _build_metric_rows(items, keys_by_sensor, title_cols=("Tag", "N")):
    """
    keys_by_sensor: dict like {
        "MQ135": "areaMq135Corr",
        "MQ136": "areaMq136Corr",
        "MQ137": "areaMq137Corr",
        "MQ138": "areaMq138Corr",
    }
    Returns rows: header + per-tag averages per sensor + ΣMQ (avg across available sensors).
    """
    sensors = ["MQ135", "MQ136", "MQ137", "MQ138"]
    acc = defaultdict(
        lambda: {
            "N": 0,
            "sum": {s: 0.0 for s in sensors},
            "cnt": {s: 0 for s in sensors},
        }
    )
    for it in items:
        tag = it.get("tagName") or "—"
        acc[tag]["N"] += 1
        for s in sensors:
            key = keys_by_sensor[s]
            v = it.get(key)
            if _is_num(v):
                acc[tag]["sum"][s] += v
                acc[tag]["cnt"][s] += 1

    header = [*title_cols, *[f"Avg {s}" for s in sensors], "ΣMQ (Avg)"]
    rows = [header]
    for tag in sorted(acc.keys()):
        a = acc[tag]
        means = []
        for s in sensors:
            c = a["cnt"][s]
            means.append((a["sum"][s] / c) if c else None)
        total_avg = (
            sum(v for v in means if v is not None)
            if any(v is not None for v in means)
            else None
        )
        rows.append(
            [
                Paragraph(tag, _ps_left),
                Paragraph(str(a["N"]), _ps_right),
                *[Paragraph(_fmt(m), _ps_right) for m in means],
                Paragraph(_fmt(total_avg), _ps_right),
            ]
        )
    return rows


def _draw_metric_table_page(c, w, h, title, subtitle, rows, base_col_widths=None):
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, h - 60, title)
    c.setFont("Helvetica", 9)
    if subtitle:
        c.drawString(50, h - 75, subtitle)

    base_col_widths = base_col_widths or [
        200,
        40,
        80,
        80,
        80,
        80,
        80,
    ]  # Tag, N, 4 sensors, Σ
    avail_w = w - 80  # 40pt margins
    col_widths = _scaled_col_widths(base_col_widths, avail_w)

    table = Table(rows, colWidths=col_widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#4e79a7")),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [colors.whitesmoke, colors.HexColor("#f7f7f7")],
                ),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    table.wrapOn(c, avail_w, h)
    table.drawOn(c, 40, h - 120 - table._height)


def build_avg_auc_per_sensor_rows(items):
    """
    Per tag, compute mean corrected AUC for each sensor:
      Avg AUC MQ135, MQ136, MQ137, MQ138
    Also show N (row count for the tag) and ΣMQ (sum of sensor means per tag).
    """
    acc = defaultdict(
        lambda: {
            "N": 0,
            "sum": {"135": 0.0, "136": 0.0, "137": 0.0, "138": 0.0},
            "cnt": {"135": 0, "136": 0, "137": 0, "138": 0},
        }
    )

    for it in items:
        tag = it.get("tagName") or "—"
        acc[tag]["N"] += 1

        v135 = it.get("areaMq135Corr")
        v136 = it.get("areaMq136Corr")
        v137 = it.get("areaMq137Corr")
        v138 = it.get("areaMq138Corr")

        if _is_num(v135):
            acc[tag]["sum"]["135"] += v135
            acc[tag]["cnt"]["135"] += 1
        if _is_num(v136):
            acc[tag]["sum"]["136"] += v136
            acc[tag]["cnt"]["136"] += 1
        if _is_num(v137):
            acc[tag]["sum"]["137"] += v137
            acc[tag]["cnt"]["137"] += 1
        if _is_num(v138):
            acc[tag]["sum"]["138"] += v138
            acc[tag]["cnt"]["138"] += 1

    rows = [
        [
            "Tag",
            "N",
            "Avg AUC MQ135",
            "Avg AUC MQ136",
            "Avg AUC MQ137",
            "Avg AUC MQ138",
            "ΣMQ (Avg)",
        ]
    ]
    for tag in sorted(acc.keys()):
        a = acc[tag]

        def mean(sensor):
            c = a["cnt"][sensor]
            return (a["sum"][sensor] / c) if c else None

        m135, m136, m137, m138 = map(mean, ["135", "136", "137", "138"])
        total_avg = sum(v for v in [m135, m136, m137, m138] if v is not None) or 0.0

        def fmt(x, nd=3):
            return "-" if x is None else f"{x:.{nd}f}"

        rows.append(
            [
                Paragraph(tag, _ps_left),
                Paragraph(str(a["N"]), _ps_right),
                Paragraph(fmt(m135), _ps_right),
                Paragraph(fmt(m136), _ps_right),
                Paragraph(fmt(m137), _ps_right),
                Paragraph(fmt(m138), _ps_right),
                Paragraph(fmt(total_avg), _ps_right),
            ]
        )
    return rows


def draw_avg_auc_per_sensor_page(c, w, h, items):
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, h - 60, "Average Corrected AUC per Sensor by Tag")
    c.setFont("Helvetica", 9)
    c.drawString(
        50,
        h - 75,
        "Means computed per tag; blank cells indicate no data for that sensor under the tag.",
    )

    data = build_avg_auc_per_sensor_rows(items)

    # Base widths then auto-scale to fit page width (40pt margins each side)
    base_col_widths = [200, 40, 90, 90, 90, 90, 90]  # sum 690 → will scale down
    avail_w = w - 80
    col_widths = _scaled_col_widths(base_col_widths, avail_w)

    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#4e79a7")),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [colors.whitesmoke, colors.HexColor("#f7f7f7")],
                ),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    table.wrapOn(c, avail_w, h)
    table.drawOn(c, 40, h - 120 - table._height)


def _safe_mean(vals):
    vs = [v for v in vals if isinstance(v, (int, float))]
    return (sum(vs) / len(vs)) if vs else None


def build_avg_table_rows(items):
    by_tag = defaultdict(
        lambda: {"n": 0, "auc_sum": 0.0, "slope_sum": 0.0, "rel_sum": 0.0}
    )
    for it in items:
        tag = it.get("tagName") or "—"
        auc_total = sum(
            v
            for v in [
                it.get("areaMq135Corr"),
                it.get("areaMq136Corr"),
                it.get("areaMq137Corr"),
                it.get("areaMq138Corr"),
            ]
            if isinstance(v, (int, float))
        )
        slope_mean = _safe_mean(
            [
                it.get("slopeMq135"),
                it.get("slopeMq136"),
                it.get("slopeMq137"),
                it.get("slopeMq138"),
            ]
        )
        rel_mean = _safe_mean(
            [
                it.get("relMq135"),
                it.get("relMq136"),
                it.get("relMq137"),
                it.get("relMq138"),
            ]
        )
        by_tag[tag]["n"] += 1
        by_tag[tag]["auc_sum"] += auc_total
        by_tag[tag]["slope_sum"] += slope_mean or 0.0
        by_tag[tag]["rel_sum"] += rel_mean or 0.0

    rows = [["Tag", "N", "Avg Corr AUC (Σ MQ)", "Avg Slope", "Avg Relative Response"]]
    for tag in sorted(by_tag):
        d, n = by_tag[tag], by_tag[tag]["n"] or 1
        rows.append(
            [
                Paragraph(tag, _ps_left),
                Paragraph(str(d["n"]), _ps_right),
                Paragraph(_fmt(d["auc_sum"] / n, 3), _ps_right),
                Paragraph(_fmt(d["slope_sum"] / n, 4), _ps_right),
                Paragraph(_fmt(d["rel_sum"] / n, 4), _ps_right),
            ]
        )
    return rows


def _scaled_col_widths(base_widths, avail_w):
    total = sum(base_widths)
    if total <= 0:
        return [avail_w]
    scale = min(1.0, avail_w / total)
    return [w * scale for w in base_widths]


def draw_avg_table_page(c, w, h, items):
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, h - 60, "Average Metrics per Tag")
    c.setFont("Helvetica", 9)
    c.drawString(
        50,
        h - 75,
        "AUC is the sum of corrected AUCs across MQ135–MQ138 per sample; slope/relative are per-sample sensor means.",
    )

    data = build_avg_table_rows(items)

    # base widths (same proportions you had), then auto-scale to fit
    base_col_widths = [200, 40, 120, 90, 120]  # sum=570 (>515), so we’ll scale
    avail_w = w - 80  # 40pt margins left/right
    col_widths = _scaled_col_widths(base_col_widths, avail_w)

    table = Table(data, colWidths=col_widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10),
                ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
                ("ALIGN", (0, 0), (0, -1), "LEFT"),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#4e79a7")),
                ("GRID", (0, 0), (-1, -1), 0.3, colors.grey),
                (
                    "ROWBACKGROUNDS",
                    (0, 1),
                    (-1, -1),
                    [colors.whitesmoke, colors.HexColor("#f7f7f7")],
                ),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    table.wrapOn(c, avail_w, h)
    table.drawOn(c, 40, h - 120 - table._height)


@bp.post("/onion/report")
def generate_report():
    data = request.get_json(silent=True) or {}

    from_str = data.get("from")
    to_str = data.get("to")
    tag_ids = data.get("tagIds") or []

    from_date = dt.datetime.fromisoformat(from_str) if from_str else None
    to_date = dt.datetime.fromisoformat(to_str) if to_str else None

    items = list_items(from_str, to_str, tag_ids)
    print(items)
    total_entries = len(items)
    total_spoiled = sum(1 for x in items if x.get("spoiled") is True)
    total_not_spoiled = sum(1 for x in items if x.get("spoiled") is False)

    if items == []:
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=A4)
        w, h = A4
        c.setFont("Helvetica-Bold", 16)
        c.drawString(50, h - 60, "Empty Dataset")
        c.showPage()
        c.setTitle("Onyun Report")
        c.save()

        dt.datetime

        buf.seek(0)
        return send_file(
            buf,
            mimetype="application/pdf",
            download_name="report.pdf",
            as_attachment=False,  # inline
        )

    stmt = select(Tags.name).where(Tags.tag_id.in_(tag_ids))
    names = db.session.execute(stmt).scalars().all()
    profiles = fetch_tag_sensor_profiles(
        n_start=1,
        n_end=160,
        from_dt=from_date,
        to_dt=to_date,
        tag_ids=tag_ids,
        corrected=True,
    )

    by_sensor = remap_profiles_by_sensor(profiles)

    print(
        "From: ",
        from_str,
        ", To: ",
        to_str,
        ", Type: ",
        str(tag_ids),
    )

    logging.info("Generating Report")
    try:
        print("Test 1")
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=A4)
        w, h = A4

        print("Test 2")
        c.setFont("Helvetica-Bold", 16)
        c.drawString(50, h - 60, "Onion Report")
        c.line(0, h - 70, w, h - 70)
        c.setFont("Helvetica", 9)
        c.drawString(
            50, h - 85, f"Generated: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        )

        y = h - 115

        c.setFont("Helvetica-Bold", 11)
        c.drawString(50, y, "How to Read This Report")
        y -= 16

        c.setFont("Helvetica", 9)

        intro_lines = [
            # MQ135
            ("- MQ135 – Overall air quality sensor.", 0),
            ("Detects a mix of gases released as onions start to deteriorate.", 1),
            ("Higher values usually mean more overall spoilage gases.", 1),
            ("", 0),
            # MQ136
            ("- MQ136 – Sulfur-gas sensor.", 0),
            ("Sensitive to sulfur-based gases (strong onion / rotten-egg smells).", 1),
            ("Higher values suggest stronger sulfur emissions linked to rot.", 1),
            ("", 0),
            # MQ137
            ("- MQ137 – Ammonia-type gas sensor.", 0),
            ("Responds to ammonia and similar gases from decomposition.", 1),
            ("Higher values indicate more active breakdown of onion tissue.", 1),
            ("", 0),
            # MQ138
            ("- MQ138 – Organic vapour sensor.", 0),
            ("Detects alcohols and other vapours as onions age or are damaged.", 1),
            ("Higher values can signal over-mature or damaged onions.", 1),
            ("", 0),
            # AUC (Area Under the Curve)
            ("- Area Under the Curve (AUC).", 0),
            ("During each test, sensors measure gas levels over a short time.", 1),
            (
                "These readings are combined into one number called AUC (total smell strength).",
                1,
            ),
        ]

        for text, indent in intro_lines:
            if text == "":
                y -= 6  # small gap between sections
                continue
            x = 50 + indent * 12  # simple indent for sub-lines
            c.drawString(x, y, text)
            y -= 11

        now_display = dt.datetime.now().strftime("%Y-%m-%d")

        if from_str and to_str:
            c.drawString(50, h - 105, f"From: {from_str}, To: {to_str}")
        elif from_str:
            c.drawString(50, h - 105, f"From: {from_str}, To: {now_display}")
        elif to_str:
            c.drawString(50, h - 105, f"Up Until: {to_str}")

        if not tag_ids == []:
            c.drawString(50, h - 115, f"Tags: {', '.join(names)}")
        data = [total_spoiled, total_not_spoiled]
        labels = ["Unhealthy", "Healthy"]

        print("Test 3")
        d = Drawing(300, 150)

        pie = Pie()
        pie.x = 250
        pie.y = 20
        pie.width = 120
        pie.height = 120

        pie.data = data
        if total_entries > 0:
            pct_labels = [
                f"{lbl} ({(val/total_entries)*100:.1f}%)"
                for lbl, val in zip(labels, data)
            ]
        else:
            pct_labels = [f"{lbl} (0%)" for lbl in labels]

        print("Test 5")
        palette = [
            colors.HexColor("#4e79a7"),
            colors.HexColor("#f28e2b"),
            colors.HexColor("#e15759"),
            colors.HexColor("#76b7b2"),
        ]

        slices = pie.slices
        n = len(pie.data)
        for i in range(n):
            s = slices[i]
            s.strokeColor = colors.white
            s.strokeWidth = 0.5
            s.fillColor = palette[i % len(palette)]

        pie.simpleLabels = False
        pie.slices.popout = 0

        d.add(
            String(
                300,
                160,
                f"Unhealthy vs Healthy Samples (Total: {total_entries})",
                fontName="Helvetica-Bold",
                fontSize=12,
                textAnchor="middle",
            )
        )
        legend = Legend()
        legend.fontName = "Helvetica"
        legend.fontSize = 8
        legend.alignment = "left"  # text alignment in the legend
        legend.dx = 8  # swatch width
        legend.dy = 8  # swatch height
        legend.dxTextSpace = 4  # gap between swatch and text
        legend.columnMaximum = 4  # wrap after N rows (or use .variColumn to auto)

        legend.x = 320
        legend.y = 0
        legend.boxAnchor = "w"

        labels = [f"{lbl} ({val})" for lbl, val in zip(labels, data)]
        legend.colorNamePairs = [
            (pie.slices[i].fillColor, labels[i]) for i in range(len(pie.data))
        ]

        print("Step 5")
        d.add(pie)
        d.add(legend)

        renderPDF.draw(d, c, 150, h - 300)  # adjust Y to fit your page layout

        x135 = [it.get("areaMq135Corr") or 0.0 for it in items]
        x136 = [it.get("areaMq136Corr") or 0.0 for it in items]
        x137 = [it.get("areaMq137Corr") or 0.0 for it in items]
        x138 = [it.get("areaMq138Corr") or 0.0 for it in items]
        yprob = [it.get("spoilProb") or 0.0 for it in items]
        flags = [bool(it.get("spoiled")) for it in items]

        # try y_mode="logit" + jitter; tweak x_clip_pct if tails are huge
        d135 = sensor_scatter(
            "MQ135: Corr AUC vs Prob",
            x135,
            yprob,
            flags,
            y_mode="logit",
            jitter=0.02,
            x_clip_pct=98,
        )
        d136 = sensor_scatter(
            "MQ136: Corr AUC vs Prob",
            x136,
            yprob,
            flags,
            y_mode="logit",
            jitter=0.02,
            x_clip_pct=98,
        )
        d137 = sensor_scatter(
            "MQ137: Corr AUC vs Prob",
            x137,
            yprob,
            flags,
            y_mode="logit",
            jitter=0.02,
            x_clip_pct=98,
        )
        d138 = sensor_scatter(
            "MQ138: Corr AUC vs Prob",
            x138,
            yprob,
            flags,
            y_mode="logit",
            jitter=0.02,
            x_clip_pct=98,
        )

        # lay out 2×2
        c.setFont("Helvetica-Bold", 14)
        left_x, right_x = 40, 320
        row1_y, row2_y = h - 520, h - 750
        renderPDF.draw(d135, c, left_x, row1_y)
        renderPDF.draw(d136, c, right_x, row1_y)
        renderPDF.draw(d137, c, left_x, row2_y)
        renderPDF.draw(d138, c, right_x, row2_y)

        print("Test 5")
        c.setFont("Helvetica", 9)
        c.showPage()
        print("Test 6")
        d_tags = pie_samples_per_tag(items)
        renderPDF.draw(d_tags, c, 50, h - 200)  # right

        tags135, vals135, n135 = _aggregate_by_tag(items, "areaMq135Corr")
        tags136, vals136, n136 = _aggregate_by_tag(items, "areaMq136Corr")
        tags137, vals137, n137 = _aggregate_by_tag(items, "areaMq137Corr")
        tags138, vals138, n138 = _aggregate_by_tag(items, "areaMq138Corr")

        d135 = sensor_bar_chart(
            "MQ135 — Avg Corrected AUC by Tag", tags135, vals135, n135
        )
        d136 = sensor_bar_chart(
            "MQ136 — Avg Corrected AUC by Tag", tags136, vals136, n136
        )
        d137 = sensor_bar_chart(
            "MQ137 — Avg Corrected AUC by Tag", tags137, vals137, n137
        )
        d138 = sensor_bar_chart(
            "MQ138 — Avg Corrected AUC by Tag", tags138, vals138, n138
        )

        # Lay them out 2×2 on a page
        c.setFont("Helvetica-Bold", 14)
        c.drawString(50, h - 220, "Per-Sensor Bar Charts (Avg Corrected AUC by Tag)")
        left_x, right_x = 40, 320
        row1_y, row2_y = h - 450, h - 660
        renderPDF.draw(d135, c, left_x, row1_y)
        renderPDF.draw(d136, c, right_x, row1_y)
        renderPDF.draw(d137, c, left_x, row2_y)
        renderPDF.draw(d138, c, right_x, row2_y)

        d_rate = spoil_rate_by_tag_chart(items)
        renderPDF.draw(d_rate, c, 320, h - 800)

        d_rate = spoil_ave_by_tag_chart(items)
        renderPDF.draw(d_rate, c, 40, h - 800)

        c.setFont("Helvetica-Bold", 12)
        c.setFont("Helvetica", 9)
        c.showPage()

        onecol_drawings = make_page_onecol_all_sensors(
            profiles, width=450, height_per_chart=180
        )

        for D in onecol_drawings:
            # center column horizontally; push down a bit from top if you like
            x = (w - 520) / 2
            y = (h - D.height) / 2
            renderPDF.draw(D, c, x, y)

            # footer/page break
            c.setFont("Helvetica", 9)
            c.showPage()

        c.setFont("Helvetica-Bold", 14)

        for i, (tag, sdict) in enumerate(sorted(profiles.items())):
            quad = make_tag_quadlines(tag, sdict, width=520, height=700)
            # center on page
            renderPDF.draw(quad, c, 40, h - 750)
            c.setFont("Helvetica", 9)
            c.showPage()

        c.setTitle("Onyun Report")
        c.save()

        dt.datetime

        print("Test 7")
        buf.seek(0)
        return send_file(
            buf,
            mimetype="application/pdf",
            download_name="report.pdf",
            as_attachment=False,  # inline
        )
    except Exception:
        logging.exception("Failed to generate report")

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500


@bp.get("/onion/tags/view")
def view_onion_tags():
    try:
        tags = Tags.query.all()
    except Exception:
        db.session.rollback()
        logging.exception("Onion View Failed")

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    payload = [
        {
            "tagId": r.tag_id,
            "name": r.name,
            "description": r.description,
            "createdAt": r.created_at,
            "isActive": r.is_active,
        }
        for r in tags
    ]

    return (
        jsonify(tags=payload),
        200,
    )


@bp.post("/onion/tags/add")
def add_onion_tag():
    data = request.get_json(silent=True) or {}
    required = ["name", "description"]
    missing = [k for k in required if data.get(k) is None]

    tagExists = db.session.execute(
        select(Tags).where(Tags.name == data["name"])
    ).one_or_none()

    if tagExists:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onion.tags.add",
                    description=f"duplicate:{data.get('name')}",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return (
            jsonify(error={"type": "tag_exists", "message": "Tag Already Exists!"}),
            500,
        )

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    try:
        tag = Tags(name=data["name"], description=data["description"])

        db.session.add(tag)
        db.session.commit()

    except IntegrityError:
        raise
    except Exception:
        db.session.rollback()
        logging.exception("Tag Registration Failed")

        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onion.tags.add",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    try:
        db.session.add(
            SystemLog(
                user_id=None,
                entity_type=3,
                action="onion.tags.add",
                description=f"added:{tag.name} id={tag.tag_id}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()

    return (
        jsonify(status="success"),
        200,
    )


@bp.post("/onion/tags/remove")
def remove_onion_tag():
    data = request.get_json(silent=True) or {}
    required = ["tagId", "userId"]
    missing = [k for k in required if data.get(k) is None]

    tag = db.session.get(Tags, data["tagId"])

    if not tag:
        raise BadRequest(description="Does not exist ")

    if missing:
        raise BadRequest(description="Missing required fields: " + ", ".join(missing))

    data = db.session.query(OnionData).filter(OnionData.tag_id == tag.tag_id).all()

    if data:
        return jsonify(error={"type": "used", "message": "Tag is used"}), 500

    try:
        db.session.delete(tag)
        db.session.commit()

    except IntegrityError:
        print("test 4")
        raise
    except Exception:
        print("test 5")
        db.session.rollback()
        logging.exception("Tag Removal Failed")
        try:
            db.session.add(
                SystemLog(
                    user_id=data.get("userId"),
                    entity_type=3,
                    action="onion.tags.remove",
                    description="server_error",
                )
            )
            db.session.commit()
        except Exception:
            print("test 3")
            db.session.rollback()

        return jsonify(error={"type": "server_error", "message": "Internal error"}), 500

    try:
        db.session.add(
            SystemLog(
                user_id=data.get("userId"),
                entity_type=3,
                action="onion.tags.remove",
                description=f"removed tag_id={data.get('tagId')}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()

    return (
        jsonify(status="success"),
        200,
    )


@bp.get("/onions/samples")
def onions_samples():
    limit_param = request.args.get("limit")
    offset_param = request.args.get("offset")

    # --- pagination (same behaviour as before) ---
    if limit_param is None:
        limit: int | None = None
    else:
        try:
            limit = int(limit_param)
            if limit < 1:
                limit = 1
            elif limit > 500:
                limit = 500
        except Exception:
            limit = None

    try:
        offset = int(offset_param) if offset_param is not None else 0
        if offset < 0:
            offset = 0
    except Exception:
        offset = 0

    total = db.session.query(func.count(OnionSample.onion_sample_id)).scalar() or 0

    # --- base query from OnionSample + tag name ---
    q = (
        db.session.query(
            OnionSample.onion_sample_id.label("sample_id"),
            OnionSample.tag_id.label("tag_id"),
            OnionSample.mq135_auc,
            OnionSample.mq136_auc,
            OnionSample.mq137_auc,
            OnionSample.mq138_auc,
            OnionSample.sent_at,
            Tags.name.label("tag_name"),
        )
        .outerjoin(Tags, Tags.tag_id == OnionSample.tag_id)
        .order_by(desc(OnionSample.sent_at))
    )

    if limit is not None:
        q = q.limit(limit)
    if offset:
        q = q.offset(offset)

    def _as_float(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    items: list[dict] = []

    for r in q.all():
        sent_at = (
            r.sent_at.isoformat()
            if r.sent_at and r.sent_at.tzinfo
            else (
                dt.datetime.fromtimestamp(
                    r.sent_at.timestamp(), tz=dt.timezone.utc
                ).isoformat()
                if r.sent_at
                else None
            )
        )

        # features for LDA – use corrected AUCs from OnionSample
        xfeat = {
            "mq135_corrected_auc": _as_float(r.mq135_auc),
            "mq136_corrected_auc": _as_float(r.mq136_auc),
            "mq137_corrected_auc": _as_float(r.mq137_auc),
            "mq138_corrected_auc": _as_float(r.mq138_auc),
        }

        spoiled, prob = spoil_decision_lda(xfeat)  # prob in [0, 1]

        items.append(
            {
                "sampleId": r.sample_id,
                "tagId": r.tag_id,
                "tagName": r.tag_name,
                "sentAt": sent_at,
                "spoilProb": prob,  # percentage of likelihood (you can *100 on FE)
                "spoiled": spoiled,  # True/False or label from your LDA wrapper
                "areaMq135Corr": _as_float(r.mq135_auc),
                "areaMq136Corr": _as_float(r.mq136_auc),
                "areaMq137Corr": _as_float(r.mq137_auc),
                "areaMq138Corr": _as_float(r.mq138_auc),
            }
        )

    return jsonify({"total": total, "items": items}), 200


@bp.get("/onions/list")
def onions_list():
    limit_param = request.args.get("limit")
    offset_param = request.args.get("offset")

    limit: int | None
    if limit_param is None:
        limit = None
    else:
        try:
            limit = int(limit_param)
            if limit < 1:
                limit = 1
            elif limit > 500:
                limit = 500
        except Exception:
            limit = None  # if bad value, treat as "no limit"
    try:
        offset = int(offset_param) if offset_param is not None else 0
        if offset < 0:
            offset = 0
    except Exception:
        offset = 0

    total = (
        db.session.query(func.count(func.distinct(OnionData.sample_id))).scalar() or 0
    )

    OD = OnionData

    mq_long = union_all(
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq135").label("sensor"),
            OD.mq135.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq136").label("sensor"),
            OD.mq136.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq137").label("sensor"),
            OD.mq137.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq138").label("sensor"),
            OD.mq138.label("mq"),
        ),
    ).cte("mq_long")

    rn = func.row_number().over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    next_value = func.lead(mq_long.c.mq).over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    numbered = select(
        mq_long.c.sample_id,
        mq_long.c.sensor,
        mq_long.c.onion_data_id,
        mq_long.c.mq,
        rn.label("rn"),
        next_value.label("next_value"),
    ).cte("numbered")

    part_numbered = [numbered.c.sample_id, numbered.c.sensor]

    value50 = func.max(case((numbered.c.rn == 50, numbered.c.mq), else_=None)).over(
        partition_by=part_numbered
    )

    after50 = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            numbered.c.rn,
            numbered.c.mq,
            value50.label("value50"),
        ).where(numbered.c.rn >= 50)
    ).cte("after50")

    part_after = [after50.c.sample_id, after50.c.sensor]

    ranked = (
        select(
            after50.c.sample_id,
            after50.c.sensor,
            after50.c.rn,
            after50.c.mq,
            after50.c.value50,
            func.dense_rank()
            .over(partition_by=part_after, order_by=desc(after50.c.mq))
            .label("rank_desc"),
        )
    ).cte("ranked")

    part_ranked = [ranked.c.sample_id, ranked.c.sensor]

    rn_at_max = func.min(case((ranked.c.rank_desc == 1, ranked.c.rn), else_=None)).over(
        partition_by=part_ranked
    )

    max_after50 = func.max(ranked.c.mq).over(partition_by=part_ranked)
    t_steps = rn_at_max - 50

    slope_win = (max_after50 - ranked.c.value50) / func.nullif(t_steps, 0)
    rel_resp_win = (max_after50 - ranked.c.value50) / func.nullif(ranked.c.value50, 0)

    features_w = (
        select(
            ranked.c.sample_id,
            ranked.c.sensor,
            slope_win.label("slope"),
            rel_resp_win.label("relative_response"),
        ).select_from(ranked)
    ).cte("features_w")

    # Collapse to one row per (sample, sensor)
    # features_w = select(
    #     after50.c.sample_id,
    #     after50.c.sensor,
    #     slope_win.label("slope"),
    #     rel_resp_win.label("relative_response"),
    # ).cte("features_w")

    features = (
        select(
            features_w.c.sample_id,
            features_w.c.sensor,
            func.max(features_w.c.slope).label("slope"),
            func.max(features_w.c.relative_response).label("relative_response"),
        ).group_by(features_w.c.sample_id, features_w.c.sensor)
    ).cte("features")

    # Pivot per sample -> columns mq135..mq138
    per_sample_feats = (
        select(
            features.c.sample_id.label("sample_id"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq135")
            .label("slope_mq135"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq136")
            .label("slope_mq136"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq137")
            .label("slope_mq137"),
            func.max(features.c.slope)
            .filter(features.c.sensor == "mq138")
            .label("slope_mq138"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq135")
            .label("rel_mq135"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq136")
            .label("rel_mq136"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq137")
            .label("rel_mq137"),
            func.max(features.c.relative_response)
            .filter(features.c.sensor == "mq138")
            .label("rel_mq138"),
        ).group_by(features.c.sample_id)
    ).cte("per_sample_feats")

    sensor_area_raw = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((numbered.c.mq + numbered.c.next_value) / 2.0).label("area_raw"),
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_raw")

    per_sample_raw = (
        select(
            sensor_area_raw.c.sample_id.label("sample_id"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq135")
            .label("area_mq135"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq136")
            .label("area_mq136"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq137")
            .label("area_mq137"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq138")
            .label("area_mq138"),
        ).group_by(sensor_area_raw.c.sample_id)
    ).cte("per_sample_raw")

    baseline = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.avg(numbered.c.mq).label("mq_base"),
        )
        .where(numbered.c.rn <= 20)  # tweak N if desired
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("baseline")

    mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
    next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

    sensor_area_corr = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
        )
        .select_from(
            numbered.join(
                baseline,
                and_(
                    baseline.c.sample_id == numbered.c.sample_id,
                    baseline.c.sensor == numbered.c.sensor,
                ),
            )
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_corr")

    per_sample_corr = (
        select(
            sensor_area_corr.c.sample_id.label("sample_id"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq135")
            .label("area_mq135_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq136")
            .label("area_mq136_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq137")
            .label("area_mq137_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq138")
            .label("area_mq138_corr"),
        ).group_by(sensor_area_corr.c.sample_id)
    ).cte("per_sample_corr")

    areas = (
        select(
            func.coalesce(
                per_sample_raw.c.sample_id, per_sample_corr.c.sample_id
            ).label("sample_id"),
            per_sample_raw.c.area_mq135,
            per_sample_raw.c.area_mq136,
            per_sample_raw.c.area_mq137,
            per_sample_raw.c.area_mq138,
            per_sample_corr.c.area_mq135_corr,
            per_sample_corr.c.area_mq136_corr,
            per_sample_corr.c.area_mq137_corr,
            per_sample_corr.c.area_mq138_corr,
        ).select_from(
            per_sample_raw.outerjoin(
                per_sample_corr,
                per_sample_corr.c.sample_id == per_sample_raw.c.sample_id,
            )
        )
    ).cte("areas")

    q = (
        db.session.query(
            OD.sample_id.label("sample_id"),
            func.count().label("count"),
            func.min(OD.timestamp_ms).label("t_min"),
            func.max(OD.timestamp_ms).label("t_max"),
            func.min(OD.sent_at).label("sent_at"),
            areas.c.area_mq135.label("area_mq135"),
            areas.c.area_mq136.label("area_mq136"),
            areas.c.area_mq137.label("area_mq137"),
            areas.c.area_mq138.label("area_mq138"),
            areas.c.area_mq135_corr.label("area_mq135_corr"),
            areas.c.area_mq136_corr.label("area_mq136_corr"),
            areas.c.area_mq137_corr.label("area_mq137_corr"),
            areas.c.area_mq138_corr.label("area_mq138_corr"),
            per_sample_feats.c.slope_mq135.label("slope_mq135"),
            per_sample_feats.c.slope_mq136.label("slope_mq136"),
            per_sample_feats.c.slope_mq137.label("slope_mq137"),
            per_sample_feats.c.slope_mq138.label("slope_mq138"),
            per_sample_feats.c.rel_mq135.label("rel_mq135"),
            per_sample_feats.c.rel_mq136.label("rel_mq136"),
            per_sample_feats.c.rel_mq137.label("rel_mq137"),
            per_sample_feats.c.rel_mq138.label("rel_mq138"),
            Tags.name.label("tag_name"),
            Tags.tag_id.label("tag_id"),
        )
        .outerjoin(areas, areas.c.sample_id == OD.sample_id)
        .outerjoin(per_sample_feats, per_sample_feats.c.sample_id == OD.sample_id)
        .join(Tags, Tags.tag_id == OD.tag_id)
        .group_by(
            OD.sample_id,
            areas.c.area_mq135,
            areas.c.area_mq136,
            areas.c.area_mq137,
            areas.c.area_mq138,
            areas.c.area_mq135_corr,
            areas.c.area_mq136_corr,
            areas.c.area_mq137_corr,
            areas.c.area_mq138_corr,
            per_sample_feats.c.slope_mq135,
            per_sample_feats.c.slope_mq136,
            per_sample_feats.c.slope_mq137,
            per_sample_feats.c.slope_mq138,
            per_sample_feats.c.rel_mq135,
            per_sample_feats.c.rel_mq136,
            per_sample_feats.c.rel_mq137,
            per_sample_feats.c.rel_mq138,
            Tags.name,
            Tags.tag_id,
        )
        .order_by(desc(func.max(OD.sent_at)))
    )

    if limit is not None:
        q = q.limit(limit)
    if offset:
        q = q.offset(offset)

    def _as_float(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    items = []
    for r in q.all():
        t_min = int(r.t_min) if r.t_min is not None else None
        t_max = int(r.t_max) if r.t_max is not None else None
        started_at = (
            dt.datetime.fromtimestamp(t_min / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_min
            else None
        )
        ended_at = (
            dt.datetime.fromtimestamp(t_max / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_max
            else None
        )
        duration_sec = (
            ((t_max - t_min) / 1000.0)
            if (t_min is not None and t_max is not None)
            else None
        )
        sent_at = (
            r.sent_at.isoformat()
            if r.sent_at and r.sent_at.tzinfo
            else (
                dt.datetime.fromtimestamp(
                    r.sent_at.timestamp(), tz=dt.timezone.utc
                ).isoformat()
                if r.sent_at
                else None
            )
        )
        xfeat = {
            "mq135_corrected_auc": r.area_mq135_corr,
            "mq136_corrected_auc": r.area_mq136_corr,
            "mq137_corrected_auc": r.area_mq137_corr,
            "mq138_corrected_auc": r.area_mq138_corr,
        }

        spoiled, prob = spoil_decision_lda(xfeat)

        items.append(
            {
                "sampleId": r.sample_id,
                "count": int(r.count or 0),
                "startedAt": started_at,
                "endedAt": ended_at,
                "sentAt": sent_at,
                "durationSec": duration_sec,
                "areaMq135": _as_float(r.area_mq135),
                "areaMq136": _as_float(r.area_mq136),
                "areaMq137": _as_float(r.area_mq137),
                "areaMq138": _as_float(r.area_mq138),
                "areaMq135Corr": _as_float(r.area_mq135_corr),
                "areaMq136Corr": _as_float(r.area_mq136_corr),
                "areaMq137Corr": _as_float(r.area_mq137_corr),
                "areaMq138Corr": _as_float(r.area_mq138_corr),
                "slopeMq135": _as_float(r.slope_mq135),
                "slopeMq136": _as_float(r.slope_mq136),
                "slopeMq137": _as_float(r.slope_mq137),
                "slopeMq138": _as_float(r.slope_mq138),
                "relMq135": _as_float(r.rel_mq135),
                "relMq136": _as_float(r.rel_mq136),
                "relMq137": _as_float(r.rel_mq137),
                "relMq138": _as_float(r.rel_mq138),
                "tagName": r.tag_name,
                "tagId": r.tag_id,
                "spoilProb": prob,
                "spoiled": spoiled,
            }
        )

    return jsonify({"total": total, "items": items}), 200


@bp.get("/onions/area/<int:sample_id>")
def onions_area(sample_id):

    OD = OnionData

    # ---- stack MQ values ----------------------------------------------------
    mq_long = union_all(
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq135").label("sensor"),
            OD.mq135.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq136").label("sensor"),
            OD.mq136.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq137").label("sensor"),
            OD.mq137.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq138").label("sensor"),
            OD.mq138.label("mq"),
        ),
    ).cte("mq_long")

    rn = func.row_number().over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )
    next_value = func.lead(mq_long.c.mq).over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    numbered = select(
        mq_long.c.sample_id,
        mq_long.c.sensor,
        mq_long.c.onion_data_id,
        mq_long.c.mq,
        rn.label("rn"),
        next_value.label("next_value"),
    ).cte("numbered")

    # ---- RAW AUC (no baseline subtraction) ----------------------------------
    sensor_area_raw = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((numbered.c.mq + numbered.c.next_value) / 2.0).label("area_raw"),
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_raw")

    per_sample_raw = (
        select(
            sensor_area_raw.c.sample_id.label("sample_id"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq135")
            .label("area_mq135"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq136")
            .label("area_mq136"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq137")
            .label("area_mq137"),
            func.sum(sensor_area_raw.c.area_raw)
            .filter(sensor_area_raw.c.sensor == "mq138")
            .label("area_mq138"),
        ).group_by(sensor_area_raw.c.sample_id)
    ).cte("per_sample_raw")

    # ---- BASELINE (avg of first 20 points per sensor) -----------------------
    baseline = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.avg(numbered.c.mq).label("mq_base"),
        )
        .where(numbered.c.rn <= 20)
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("baseline")

    # corrected values (clamped >= 0)
    mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
    next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

    # ---- CORRECTED AUC (Δt=1s) ----------------------------------------------
    sensor_area_corr = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
        )
        .select_from(
            numbered.join(
                baseline,
                and_(
                    baseline.c.sample_id == numbered.c.sample_id,
                    baseline.c.sensor == numbered.c.sensor,
                ),
            )
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_corr")

    per_sample_corr = (
        select(
            sensor_area_corr.c.sample_id.label("sample_id"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq135")
            .label("area_mq135_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq136")
            .label("area_mq136_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq137")
            .label("area_mq137_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq138")
            .label("area_mq138_corr"),
        ).group_by(sensor_area_corr.c.sample_id)
    ).cte("per_sample_corr")

    # ---- join raw + corrected on sample_id ----------------------------------
    areas = (
        select(
            func.coalesce(
                per_sample_raw.c.sample_id, per_sample_corr.c.sample_id
            ).label("sample_id"),
            per_sample_raw.c.area_mq135,
            per_sample_raw.c.area_mq136,
            per_sample_raw.c.area_mq137,
            per_sample_raw.c.area_mq138,
            per_sample_corr.c.area_mq135_corr,
            per_sample_corr.c.area_mq136_corr,
            per_sample_corr.c.area_mq137_corr,
            per_sample_corr.c.area_mq138_corr,
        ).select_from(
            per_sample_raw.outerjoin(
                per_sample_corr,
                per_sample_corr.c.sample_id == per_sample_raw.c.sample_id,
            )
        )
    ).cte("areas")

    q = (
        db.session.query(
            OD.sample_id.label("sample_id"),
            func.count().label("count"),
            func.min(OD.timestamp_ms).label("t_min"),
            func.max(OD.timestamp_ms).label("t_max"),
            func.min(OD.sent_at).label("sent_at"),
            areas.c.area_mq135.label("area_mq135"),
            areas.c.area_mq136.label("area_mq136"),
            areas.c.area_mq137.label("area_mq137"),
            areas.c.area_mq138.label("area_mq138"),
            areas.c.area_mq135_corr.label("area_mq135_corr"),
            areas.c.area_mq136_corr.label("area_mq136_corr"),
            areas.c.area_mq137_corr.label("area_mq137_corr"),
            areas.c.area_mq138_corr.label("area_mq138_corr"),
            Tags.name.label("tag_name"),
            Tags.tag_id.label("tag_id"),
        )
        .outerjoin(areas, areas.c.sample_id == OD.sample_id)
        .join(Tags, Tags.tag_id == OD.tag_id)
        .group_by(
            OD.sample_id,
            areas.c.area_mq135,
            areas.c.area_mq136,
            areas.c.area_mq137,
            areas.c.area_mq138,
            areas.c.area_mq135_corr,
            areas.c.area_mq136_corr,
            areas.c.area_mq137_corr,
            areas.c.area_mq138_corr,
            Tags.name,
            Tags.tag_id,
        )
        .order_by(desc(func.max(OD.sent_at)))
        .filter(OD.sample_id == sample_id)
    )

    def _as_float(x):
        try:
            return float(x) if x is not None else None
        except Exception:
            return None

    items = []
    for r in q.all():
        t_min = int(r.t_min) if r.t_min is not None else None
        t_max = int(r.t_max) if r.t_max is not None else None
        started_at = (
            dt.datetime.fromtimestamp(t_min / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_min
            else None
        )
        ended_at = (
            dt.datetime.fromtimestamp(t_max / 1000.0, tz=dt.timezone.utc).isoformat()
            if t_max
            else None
        )
        duration_sec = (
            ((t_max - t_min) / 1000.0)
            if (t_min is not None and t_max is not None)
            else None
        )
        sent_at = (
            r.sent_at.isoformat()
            if r.sent_at and r.sent_at.tzinfo
            else (
                dt.datetime.fromtimestamp(
                    r.sent_at.timestamp(), tz=dt.timezone.utc
                ).isoformat()
                if r.sent_at
                else None
            )
        )

        prob, spoiled = _predict_spoilage_raw(
            r.area_mq135_corr,
            r.area_mq136_corr,
            r.area_mq137_corr,
            r.area_mq138_corr,
        )

        items.append(
            {
                "sampleId": r.sample_id,
                "count": int(r.count or 0),
                "startedAt": started_at,
                "endedAt": ended_at,
                "sentAt": sent_at,
                "durationSec": duration_sec,
                # Raw AUC
                "areaMq135": _as_float(r.area_mq135),
                "areaMq136": _as_float(r.area_mq136),
                "areaMq137": _as_float(r.area_mq137),
                "areaMq138": _as_float(r.area_mq138),
                # Baseline-corrected AUC
                "areaMq135Corr": _as_float(r.area_mq135_corr),
                "areaMq136Corr": _as_float(r.area_mq136_corr),
                "areaMq137Corr": _as_float(r.area_mq137_corr),
                "areaMq138Corr": _as_float(r.area_mq138_corr),
                "tagName": r.tag_name,
                "tagId": r.tag_id,
                "spoilProb": prob,
                "spoiled": bool(spoiled) if spoiled is not None else None,
            }
        )
    try:
        db.session.add(
            SystemLog(
                user_id=None,
                entity_type=3,
                action="onions.area",
                description=f"sample_id={sample_id} items={len(items)}",
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()

    print(items)
    return jsonify({"items": items}), 200


@bp.get("/onions/auc_csv")
def onions_auc_csv():
    try:
        # Build the same CTEs as in the reference code
        OD = OnionData

        mq_long = union_all(
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq135").label("sensor"),
                OD.mq135.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq136").label("sensor"),
                OD.mq136.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq137").label("sensor"),
                OD.mq137.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq138").label("sensor"),
                OD.mq138.label("mq"),
            ),
        ).cte("mq_long")

        rn = func.row_number().over(
            partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
            order_by=mq_long.c.onion_data_id,
        )
        next_value = func.lead(mq_long.c.mq).over(
            partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
            order_by=mq_long.c.onion_data_id,
        )

        numbered = select(
            mq_long.c.sample_id,
            mq_long.c.sensor,
            mq_long.c.onion_data_id,
            mq_long.c.mq,
            rn.label("rn"),
            next_value.label("next_value"),
        ).cte("numbered")

        part_numbered = [numbered.c.sample_id, numbered.c.sensor]

        # value at rn=50 for each (sample, sensor)
        value50 = func.max(case((numbered.c.rn == 50, numbered.c.mq), else_=None)).over(
            partition_by=part_numbered
        )

        # rows at/after rn >= 50 (carry baseline forward)
        after50 = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                numbered.c.rn,
                numbered.c.mq,
                value50.label("value50"),
            ).where(numbered.c.rn >= 50)
        ).cte("after50")

        part_after = [after50.c.sample_id, after50.c.sensor]

        # first occurrence of the maximum at/after 50 (avoid nested windows)
        rn_at_max = func.first_value(after50.c.rn).over(
            partition_by=part_after,
            order_by=(desc(after50.c.mq), after50.c.rn),
        )
        max_after50 = func.first_value(after50.c.mq).over(
            partition_by=part_after,
            order_by=(desc(after50.c.mq), after50.c.rn),
        )

        t_steps = rn_at_max - 50
        slope_win = (max_after50 - after50.c.value50) / func.nullif(t_steps, 0)
        relresp_win = (max_after50 - after50.c.value50) / func.nullif(
            after50.c.value50, 0
        )

        features_w = (
            select(
                after50.c.sample_id,
                after50.c.sensor,
                slope_win.label("slope"),
                relresp_win.label("relresp"),
            )
        ).cte("features_w")

        # one row per (sample, sensor)
        features = (
            select(
                features_w.c.sample_id,
                features_w.c.sensor,
                func.max(features_w.c.slope).label("slope"),
                func.max(features_w.c.relresp).label("relresp"),
            ).group_by(features_w.c.sample_id, features_w.c.sensor)
        ).cte("features")

        # pivot to per-sample columns we need:
        per_sample_feats = (
            select(
                features.c.sample_id.label("sample_id"),
                # slope (mq135)
                func.max(features.c.slope)
                .filter(features.c.sensor == "mq135")
                .label("slope_mq135"),
                func.max(features.c.slope)
                .filter(features.c.sensor == "mq136")
                .label("slope_mq136"),
                func.max(features.c.slope)
                .filter(features.c.sensor == "mq137")
                .label("slope_mq137"),
                func.max(features.c.slope)
                .filter(features.c.sensor == "mq138")
                .label("slope_mq138"),
                # relative response (mq136, mq137)
                func.max(features.c.relresp)
                .filter(features.c.sensor == "mq135")
                .label("rel_mq135"),
                func.max(features.c.relresp)
                .filter(features.c.sensor == "mq136")
                .label("rel_mq136"),
                func.max(features.c.relresp)
                .filter(features.c.sensor == "mq137")
                .label("rel_mq137"),
                func.max(features.c.relresp)
                .filter(features.c.sensor == "mq138")
                .label("rel_mq138"),
            ).group_by(features.c.sample_id)
        ).cte("per_sample_feats")

        baseline = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                func.avg(numbered.c.mq).label("mq_base"),
            )
            .where(numbered.c.rn <= 20)
            .group_by(numbered.c.sample_id, numbered.c.sensor)
        ).cte("baseline")

        mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
        next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

        sensor_area_corr = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
            )
            .select_from(
                numbered.join(
                    baseline,
                    and_(
                        baseline.c.sample_id == numbered.c.sample_id,
                        baseline.c.sensor == numbered.c.sensor,
                    ),
                )
            )
            .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
            .group_by(numbered.c.sample_id, numbered.c.sensor)
        ).cte("sensor_area_corr")

        per_sample_corr = (
            select(
                sensor_area_corr.c.sample_id.label("sample_id"),
                func.sum(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq135")
                .label("area_mq135_corr"),
                func.sum(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq136")
                .label("area_mq136_corr"),
                func.sum(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq137")
                .label("area_mq137_corr"),
                func.sum(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq138")
                .label("area_mq138_corr"),
            ).group_by(sensor_area_corr.c.sample_id)
        ).cte("per_sample_corr")

        # Get distinct sample_id and tag_name mapping
        distinct_samples = (
            db.session.query(OD.sample_id, Tags.name.label("tag_name"))
            .join(Tags, Tags.tag_id == OD.tag_id)
            .distinct(OD.sample_id)
            .subquery()
        )

        q = (
            db.session.query(
                per_sample_corr.c.sample_id,
                distinct_samples.c.tag_name,
                per_sample_corr.c.area_mq135_corr,
                per_sample_corr.c.area_mq136_corr,
                per_sample_corr.c.area_mq137_corr,
                per_sample_corr.c.area_mq138_corr,
                per_sample_feats.c.slope_mq135,
                per_sample_feats.c.slope_mq136,
                per_sample_feats.c.slope_mq137,
                per_sample_feats.c.slope_mq138,
                per_sample_feats.c.rel_mq135,
                per_sample_feats.c.rel_mq136,
                per_sample_feats.c.rel_mq137,
                per_sample_feats.c.rel_mq138,
            )
            .join(
                distinct_samples,
                distinct_samples.c.sample_id == per_sample_corr.c.sample_id,
            )
            .outerjoin(
                per_sample_feats,
                per_sample_feats.c.sample_id == per_sample_corr.c.sample_id,
            )
            .order_by(per_sample_corr.c.sample_id)
        )

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow(
            [
                "sample_id",
                "tag_name",
                "mq135_corrected_auc",
                "mq136_corrected_auc",
                "mq137_corrected_auc",
                "mq138_corrected_auc",
                "mq135_slope",
                "mq136_slope",
                "mq137_slope",
                "mq138_slope",
                "mq135_relative_response",
                "mq136_relative_response",
                "mq137_relative_response",
                "mq138_relative_response",
            ]
        )

        for row in q.all():
            writer.writerow(
                [
                    row.sample_id,
                    row.tag_name,
                    row.area_mq135_corr,
                    row.area_mq136_corr,
                    row.area_mq137_corr,
                    row.area_mq138_corr,
                    row.slope_mq135 or 0,
                    row.slope_mq136 or 0,
                    row.slope_mq137 or 0,
                    row.slope_mq138 or 0,
                    row.rel_mq135 or 0,
                    row.rel_mq136 or 0,
                    row.rel_mq137 or 0,
                    row.rel_mq138 or 0,
                ]
            )

        response = Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-disposition": "attachment; filename=corrected_auc.csv"},
        )
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onions.auc_csv",
                    description="exported corrected_auc.csv",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return response

    except Exception as e:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onions.auc_csv",
                    description=f"server_error:{str(e)}",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return jsonify({"error": str(e)}), 500


@bp.get("/onions/auc_plus_slope_csv")
def onions_auc_plus_slope_csv():
    try:
        OD = OnionData

        # 1) Long form (sensor, mq)
        mq_long = union_all(
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq135").label("sensor"),
                OD.mq135.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq136").label("sensor"),
                OD.mq136.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq137").label("sensor"),
                OD.mq137.label("mq"),
            ),
            select(
                OD.sample_id,
                OD.onion_data_id,
                literal("mq138").label("sensor"),
                OD.mq138.label("mq"),
            ),
        ).cte("mq_long")

        # 2) Index each series by acquisition order and get the next value (for trapezoid AUC)
        rn = func.row_number().over(
            partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
            order_by=mq_long.c.onion_data_id,
        )
        next_value = func.lead(mq_long.c.mq).over(
            partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
            order_by=mq_long.c.onion_data_id,
        )

        numbered = select(
            mq_long.c.sample_id,
            mq_long.c.sensor,
            mq_long.c.onion_data_id,
            mq_long.c.mq,
            rn.label("rn"),
            next_value.label("next_value"),
        ).cte("numbered")

        # 3) Baseline = avg of first 20
        baseline = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                func.avg(numbered.c.mq).label("mq_base"),
            )
            .where(numbered.c.rn <= 20)
            .group_by(numbered.c.sample_id, numbered.c.sensor)
        ).cte("baseline")

        # 4) Corrected values (>=0)
        mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
        next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

        # 5) AUC (trapezoidal) from rn>=50
        sensor_area_corr = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
            )
            .select_from(
                numbered.join(
                    baseline,
                    and_(
                        baseline.c.sample_id == numbered.c.sample_id,
                        baseline.c.sensor == numbered.c.sensor,
                    ),
                )
            )
            .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
            .group_by(numbered.c.sample_id, numbered.c.sensor)
        ).cte("sensor_area_corr")

        per_sample_auc = (
            select(
                sensor_area_corr.c.sample_id.label("sample_id"),
                func.max(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq135")
                .label("auc_mq135"),
                func.max(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq136")
                .label("auc_mq136"),
                func.max(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq137")
                .label("auc_mq137"),
                func.max(sensor_area_corr.c.area_corr)
                .filter(sensor_area_corr.c.sensor == "mq138")
                .label("auc_mq138"),
            ).group_by(sensor_area_corr.c.sample_id)
        ).cte("per_sample_auc")

        # 6) Data at rn == 50 (value + id)
        data_at_50 = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                numbered.c.onion_data_id.label("id_50"),
                (numbered.c.mq - baseline.c.mq_base).label("corr_50"),
            )
            .select_from(
                numbered.join(
                    baseline,
                    and_(
                        baseline.c.sample_id == numbered.c.sample_id,
                        baseline.c.sensor == numbered.c.sensor,
                    ),
                )
            )
            .where(numbered.c.rn == 50)
        ).cte("data_at_50")

        # 7) Rows after 50 with corrected value and a rank to find the arg-max
        post50 = (
            select(
                numbered.c.sample_id,
                numbered.c.sensor,
                numbered.c.onion_data_id,
                (numbered.c.mq - baseline.c.mq_base).label("corr_val"),
                func.row_number()
                .over(
                    partition_by=[numbered.c.sample_id, numbered.c.sensor],
                    order_by=(
                        (numbered.c.mq - baseline.c.mq_base).desc(),
                        numbered.c.onion_data_id.asc(),
                    ),
                )
                .label("rank_max"),
            )
            .select_from(
                numbered.join(
                    baseline,
                    and_(
                        baseline.c.sample_id == numbered.c.sample_id,
                        baseline.c.sensor == numbered.c.sensor,
                    ),
                )
            )
            .where(numbered.c.rn >= 50)
        ).cte("post50")

        # 8) The actual max row (arg-max corrected value) after 50
        max_after_50 = (
            select(
                post50.c.sample_id,
                post50.c.sensor,
                post50.c.onion_data_id.label("id_max"),
                post50.c.corr_val.label("corr_max"),
            ).where(post50.c.rank_max == 1)
        ).cte("max_after_50")

        # 9) Slope between rn=50 and arg-max after 50
        slope_calc = (
            select(
                data_at_50.c.sample_id,
                data_at_50.c.sensor,
                (
                    (max_after_50.c.corr_max - data_at_50.c.corr_50)
                    / func.nullif((max_after_50.c.id_max - data_at_50.c.id_50), 0)
                ).label("slope"),
            ).select_from(
                data_at_50.join(
                    max_after_50,
                    and_(
                        data_at_50.c.sample_id == max_after_50.c.sample_id,
                        data_at_50.c.sensor == max_after_50.c.sensor,
                    ),
                )
            )
        ).cte("slope_calc")

        per_sample_slope = (
            select(
                slope_calc.c.sample_id.label("sample_id"),
                func.max(slope_calc.c.slope)
                .filter(slope_calc.c.sensor == "mq135")
                .label("slope_mq135"),
                func.max(slope_calc.c.slope)
                .filter(slope_calc.c.sensor == "mq136")
                .label("slope_mq136"),
                func.max(slope_calc.c.slope)
                .filter(slope_calc.c.sensor == "mq137")
                .label("slope_mq137"),
                func.max(slope_calc.c.slope)
                .filter(slope_calc.c.sensor == "mq138")
                .label("slope_mq138"),
            ).group_by(slope_calc.c.sample_id)
        ).cte("per_sample_slope")

        # 10) Distinct sample ↔ tag
        distinct_samples = (
            db.session.query(OD.sample_id, Tags.name.label("tag_name"))
            .join(Tags, Tags.tag_id == OD.tag_id)
            .distinct(OD.sample_id)
            .subquery()
        )

        # 11) Final query joining AUC + Slope
        q = (
            db.session.query(
                per_sample_auc.c.sample_id,
                distinct_samples.c.tag_name,
                per_sample_auc.c.auc_mq135,
                per_sample_auc.c.auc_mq136,
                per_sample_auc.c.auc_mq137,
                per_sample_auc.c.auc_mq138,
                per_sample_slope.c.slope_mq135,
                per_sample_slope.c.slope_mq136,
                per_sample_slope.c.slope_mq137,
                per_sample_slope.c.slope_mq138,
            )
            .join(
                distinct_samples,
                distinct_samples.c.sample_id == per_sample_auc.c.sample_id,
            )
            .join(
                per_sample_slope,
                per_sample_slope.c.sample_id == per_sample_auc.c.sample_id,
            )
            .order_by(per_sample_auc.c.sample_id)
        )

        # 12) CSV
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "sample_id",
                "tag_name",
                "mq135_corrected_auc",
                "mq136_corrected_auc",
                "mq137_corrected_auc",
                "mq138_corrected_auc",
                "mq135_slope",
                "mq136_slope",
                "mq137_slope",
                "mq138_slope",
            ]
        )
        for row in q.all():
            writer.writerow(
                [
                    row.sample_id,
                    row.tag_name,
                    row.auc_mq135,
                    row.auc_mq136,
                    row.auc_mq137,
                    row.auc_mq138,
                    row.slope_mq135,
                    row.slope_mq136,
                    row.slope_mq137,
                    row.slope_mq138,
                ]
            )

        response = Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-disposition": "attachment; filename=auc_plus_slope.csv"},
        )

        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onions.auc_plus_slope_csv",
                    description="exported auc_plus_slope.csv",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return response

    except Exception as e:
        try:
            db.session.add(
                SystemLog(
                    user_id=None,
                    entity_type=3,
                    action="onions.auc_plus_slope_csv",
                    description=f"server_error:{str(e)}",
                )
            )
            db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({"error": str(e)}), 500


def backfill_onion_samples():
    OD = OnionData

    # --- same CTE pipeline as onions_list (trimmed comments) ---

    mq_long = union_all(
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq135").label("sensor"),
            OD.mq135.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq136").label("sensor"),
            OD.mq136.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq137").label("sensor"),
            OD.mq137.label("mq"),
        ),
        select(
            OD.sample_id,
            OD.onion_data_id,
            literal("mq138").label("sensor"),
            OD.mq138.label("mq"),
        ),
    ).cte("mq_long")

    rn = func.row_number().over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    next_value = func.lead(mq_long.c.mq).over(
        partition_by=[mq_long.c.sample_id, mq_long.c.sensor],
        order_by=mq_long.c.onion_data_id,
    )

    numbered = select(
        mq_long.c.sample_id,
        mq_long.c.sensor,
        mq_long.c.onion_data_id,
        mq_long.c.mq,
        rn.label("rn"),
        next_value.label("next_value"),
    ).cte("numbered")

    # baseline (avg of first 20 points)
    baseline = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.avg(numbered.c.mq).label("mq_base"),
        )
        .where(numbered.c.rn <= 20)
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("baseline")

    mq_corr = func.greatest(numbered.c.mq - baseline.c.mq_base, 0.0)
    next_corr = func.greatest(numbered.c.next_value - baseline.c.mq_base, 0.0)

    sensor_area_corr = (
        select(
            numbered.c.sample_id,
            numbered.c.sensor,
            func.sum((mq_corr + next_corr) / 2.0).label("area_corr"),
        )
        .select_from(
            numbered.join(
                baseline,
                and_(
                    baseline.c.sample_id == numbered.c.sample_id,
                    baseline.c.sensor == numbered.c.sensor,
                ),
            )
        )
        .where(and_(numbered.c.rn >= 50, numbered.c.next_value.isnot(None)))
        .group_by(numbered.c.sample_id, numbered.c.sensor)
    ).cte("sensor_area_corr")

    per_sample_corr = (
        select(
            sensor_area_corr.c.sample_id.label("sample_id"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq135")
            .label("area_mq135_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq136")
            .label("area_mq136_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq137")
            .label("area_mq137_corr"),
            func.sum(sensor_area_corr.c.area_corr)
            .filter(sensor_area_corr.c.sensor == "mq138")
            .label("area_mq138_corr"),
        ).group_by(sensor_area_corr.c.sample_id)
    ).cte("per_sample_corr")

    # --- final query: one row per sample_id with corrected AUC + tag + sent_at ---

    agg = (
        db.session.query(
            OD.sample_id.label("sample_id"),
            func.min(OD.sent_at).label("sent_at"),
            func.max(OD.tag_id).label("tag_id"),  # tags are constant per batch
            per_sample_corr.c.area_mq135_corr,
            per_sample_corr.c.area_mq136_corr,
            per_sample_corr.c.area_mq137_corr,
            per_sample_corr.c.area_mq138_corr,
        )
        .outerjoin(per_sample_corr, per_sample_corr.c.sample_id == OD.sample_id)
        .group_by(
            OD.sample_id,
            per_sample_corr.c.area_mq135_corr,
            per_sample_corr.c.area_mq136_corr,
            per_sample_corr.c.area_mq137_corr,
            per_sample_corr.c.area_mq138_corr,
        )
    )

    rows = agg.all()

    samples_to_insert = []

    for r in rows:
        # avoid duplicates if you might call this twice
        exists = (
            db.session.query(OnionSample).filter_by(onion_sample_id=r.sample_id).first()
        )
        if exists:
            continue

        samples_to_insert.append(
            OnionSample(
                onion_sample_id=int(r.sample_id),
                tag_id=int(r.tag_id) if r.tag_id is not None else None,
                mq135_auc=r.area_mq135_corr,
                mq136_auc=r.area_mq136_corr,
                mq137_auc=r.area_mq137_corr,
                mq138_auc=r.area_mq138_corr,
                sent_at=r.sent_at,
            )
        )

    if samples_to_insert:
        db.session.bulk_save_objects(samples_to_insert)
        db.session.commit()

    return len(samples_to_insert)
