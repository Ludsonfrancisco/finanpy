from decimal import Decimal

from django import template
from django.utils.safestring import mark_safe

register = template.Library()


def format_brl_number(value) -> str:
    """Format Decimal as pt-BR grouped number without currency prefix (e.g. 1.908,00)."""
    if value is None:
        return '0,00'
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    negative = dec < Decimal('0.00')
    abs_val = abs(dec).quantize(Decimal('0.01'))
    raw = f'{abs_val:,.2f}'
    grouped = raw.replace(',', '_').replace('.', ',').replace('_', '.')
    return f'-{grouped}' if negative else grouped


@register.filter
def brl(value) -> str:
    return format_brl_number(value)


@register.filter
def brl_signed(value) -> str:
    if value is None:
        return '0,00'
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    formatted = format_brl_number(abs(dec))
    if dec > Decimal('0.00'):
        return f'+ {formatted}'
    if dec < Decimal('0.00'):
        return f'- {formatted}'
    return formatted


def _smooth_curve_path(pts: list[tuple[float, float]]) -> str:
    """Build smooth cubic Bézier path string through ordered (x, y) points."""
    if not pts:
        return ''
    if len(pts) == 1:
        return f'M {pts[0][0]:.1f} {pts[0][1]:.1f}'
    d = [f'M {pts[0][0]:.1f} {pts[0][1]:.1f}']
    for i in range(len(pts) - 1):
        x1, y1 = pts[i]
        x2, y2 = pts[i + 1]
        mx = (x1 + x2) / 2
        d.append(f'C {mx:.1f} {y1:.1f}, {mx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}')
    return ' '.join(d)


@register.simple_tag
def projection_chart_svg(series: list[dict], width: int = 840, height: int = 212) -> str:
    """Render modern dual smooth area + spline SVG chart (zero CDN, zero purple)."""
    if not series:
        return ''

    max_val = max(
        (max(float(s['income']), float(s['expenses'])) for s in series),
        default=0.0,
    )
    if max_val <= 0:
        return mark_safe(
            '<div class="chart-empty">Adicione entradas e compromissos para ver a curva dos próximos meses.</div>'
        )

    scale_max = max_val * 1.14
    pad_l, pad_r, pad_t, pad_b = 44, 18, 28, 30
    usable_w = width - pad_l - pad_r
    usable_h = height - pad_t - pad_b
    baseline_y = pad_t + usable_h
    step = usable_w / max(len(series), 1)

    parts: list[str] = [
        '<defs>'
        '<linearGradient id="mx-inc-area" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#138463" stop-opacity="0.18"/>'
        '<stop offset="100%" stop-color="#138463" stop-opacity="0.00"/>'
        '</linearGradient>'
        '<linearGradient id="mx-exp-area" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#C84D42" stop-opacity="0.16"/>'
        '<stop offset="100%" stop-color="#C84D42" stop-opacity="0.00"/>'
        '</linearGradient>'
        '</defs>'
    ]

    for frac in (0.0, 0.33, 0.66, 1.0):
        val = scale_max * frac
        y = pad_t + usable_h * (1 - frac)
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            'stroke="rgba(15, 23, 42, 0.06)" stroke-width="1"/>'
        )
        lbl = '0' if frac == 0 else (f'{val / 1000:.0f}k' if val >= 1000 else f'{val:.0f}')
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'font-size="10.5" font-weight="500" fill="#8A92A1">{lbl}</text>'
        )

    inc_pts: list[tuple[float, float]] = []
    exp_pts: list[tuple[float, float]] = []
    turn_idx: int | None = None
    for idx, item in enumerate(series):
        cx = pad_l + step * idx + step / 2
        inc_y = baseline_y - (float(item['income']) / scale_max) * usable_h
        exp_y = baseline_y - (float(item['expenses']) / scale_max) * usable_h
        inc_pts.append((cx, inc_y))
        exp_pts.append((cx, exp_y))

        positive = item['surplus'] >= Decimal('0.00')
        if turn_idx is None and positive and item['expenses'] > Decimal('0.00'):
            turn_idx = idx

        if item.get('is_current'):
            parts.append(
                f'<rect x="{cx - step * 0.42:.1f}" y="{pad_t - 6}" width="{step * 0.84:.1f}" '
                f'height="{usable_h + 12:.1f}" rx="10" fill="rgba(184, 134, 59, 0.07)"/>'
                f'<line x1="{cx:.1f}" y1="{pad_t - 2}" x2="{cx:.1f}" y2="{baseline_y:.1f}" '
                'stroke="rgba(184, 134, 59, 0.35)" stroke-width="1" stroke-dasharray="3 3"/>'
            )

    inc_line = _smooth_curve_path(inc_pts)
    exp_line = _smooth_curve_path(exp_pts)
    if len(inc_pts) >= 2:
        inc_area = (
            f'{inc_line} L {inc_pts[-1][0]:.1f} {baseline_y:.1f} '
            f'L {inc_pts[0][0]:.1f} {baseline_y:.1f} Z'
        )
        exp_area = (
            f'{exp_line} L {exp_pts[-1][0]:.1f} {baseline_y:.1f} '
            f'L {exp_pts[0][0]:.1f} {baseline_y:.1f} Z'
        )
        parts.append(f'<path d="{inc_area}" fill="url(#mx-inc-area)"/>')
        parts.append(f'<path d="{exp_area}" fill="url(#mx-exp-area)"/>')
        parts.append(
            f'<path d="{inc_line}" fill="none" stroke="#138463" stroke-width="2.2" stroke-linecap="round"/>'
        )
        parts.append(
            f'<path d="{exp_line}" fill="none" stroke="#C84D42" stroke-width="2.4" stroke-linecap="round"/>'
        )

    for idx, item in enumerate(series):
        cx, inc_y = inc_pts[idx]
        _, exp_y = exp_pts[idx]
        is_cur = bool(item.get('is_current'))
        r = '4.5' if is_cur else '3.0'
        if is_cur:
            parts.append(
                f'<circle cx="{cx:.1f}" cy="{exp_y:.1f}" r="9" fill="rgba(200, 77, 66, 0.14)"/>'
                f'<circle cx="{cx:.1f}" cy="{inc_y:.1f}" r="8" fill="rgba(19, 132, 99, 0.14)"/>'
            )
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{inc_y:.1f}" r="{r}" fill="#FAF9F6" stroke="#138463" stroke-width="2"/>'
        )
        parts.append(
            f'<circle cx="{cx:.1f}" cy="{exp_y:.1f}" r="{r}" fill="#FAF9F6" stroke="#C84D42" stroke-width="2"/>'
        )
        lbl_fill = '#171614' if is_cur else '#5C5852'
        lbl_wt = '700' if is_cur else '500'
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 9}" text-anchor="middle" '
            f'font-size="11.5" font-weight="{lbl_wt}" fill="{lbl_fill}">{item["label"]}</text>'
        )

    if turn_idx is not None and turn_idx < len(inc_pts):
        tx, ty = inc_pts[turn_idx]
        bx = max(pad_l, min(tx - 66, width - pad_r - 134))
        by = max(2.0, min(ty, exp_pts[turn_idx][1]) - 30)
        m_lbl = series[turn_idx]['label']
        parts.append(
            f'<g transform="translate({bx:.1f}, {by:.1f})">'
            '<rect width="132" height="22" rx="6" fill="#1A1B1E"/>'
            f'<text x="66" y="14.5" text-anchor="middle" font-size="10.5" font-weight="600" fill="#F5F3EE">{m_lbl}: saldo no azul</text>'
            '</g>'
        )

    for idx, item in enumerate(series):
        cx = pad_l + step * idx + step / 2
        col_x = pad_l + step * idx + 2
        col_w = max(12.0, step - 4)
        cx_pct = (cx / width) * 100.0
        m_key = item.get('key', '')
        inc_fmt = format_brl_number(item['income'])
        exp_fmt = format_brl_number(item['expenses'])
        sur_fmt = brl_signed(item['surplus'])
        pos_flag = '1' if item['surplus'] >= Decimal('0.00') else '0'
        parts.append(
            f'<g class="mx-chart-col" data-month-key="{m_key}" '
            f'data-label="{item["label"]}" '
            f'data-income="R$ {inc_fmt}" '
            f'data-expenses="R$ {exp_fmt}" '
            f'data-surplus="R$ {sur_fmt}" '
            f'data-positive="{pos_flag}" '
            f'data-cx-pct="{cx_pct:.2f}" '
            f'role="button" tabindex="0" '
            f'aria-label="Abrir {item["label"]}">'
            f'<line class="mx-chart-guide" x1="{cx:.1f}" y1="{pad_t - 4}" x2="{cx:.1f}" y2="{baseline_y:.1f}"/>'
            f'<rect class="mx-chart-hit" x="{col_x:.1f}" y="{pad_t - 8}" '
            f'width="{col_w:.1f}" height="{usable_h + 34:.1f}" rx="8"/>'
            '</g>'
        )

    svg = (
        f'<svg class="proj-svg" viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Gráfico de entradas e saídas por mês">'
        + ''.join(parts)
        + '</svg>'
    )
    return mark_safe(svg)
