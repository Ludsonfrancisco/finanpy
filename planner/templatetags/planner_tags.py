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


@register.simple_tag
def projection_chart_svg(series: list[dict], width: int = 840, height: int = 196) -> str:
    """Render crisp server-side SVG bar + smooth trend curve chart (zero CDN)."""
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

    # Round ceiling up nicely
    scale_max = max_val * 1.12
    pad_l, pad_r, pad_t, pad_b = 46, 16, 28, 28
    usable_w = width - pad_l - pad_r
    usable_h = height - pad_t - pad_b
    step = usable_w / max(len(series), 1)
    bw = min(18, max(10, int(step * 0.22)))

    parts: list[str] = []
    for frac in (0.33, 0.66, 1.0):
        val = scale_max * frac
        y = pad_t + usable_h * (1 - frac)
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
            'stroke="#DED8CD" stroke-width="1"/>'
        )
        lbl = f'{val / 1000:.0f}k' if val >= 1000 else f'{val:.0f}'
        parts.append(
            f'<text x="{pad_l - 8}" y="{y + 3.5:.1f}" text-anchor="end" '
            f'font-size="10.5" font-weight="500" fill="#807B72">{lbl}</text>'
        )

    trend_pts: list[tuple[float, float]] = []
    turn_idx: int | None = None
    for idx, item in enumerate(series):
        cx = pad_l + step * idx + step / 2
        inc_h = (float(item['income']) / scale_max) * usable_h
        exp_h = (float(item['expenses']) / scale_max) * usable_h
        inc_y = pad_t + usable_h - inc_h
        exp_y = pad_t + usable_h - exp_h
        trend_pts.append((cx + bw / 2 + 2, exp_y))

        positive = item['surplus'] >= Decimal('0.00')
        if turn_idx is None and positive and item['expenses'] > Decimal('0.00'):
            turn_idx = idx

        if item.get('is_current'):
            parts.append(
                f'<rect x="{cx - bw - 10:.1f}" y="{pad_t - 6}" width="{bw * 2 + 20:.1f}" '
                f'height="{usable_h + 10:.1f}" rx="8" fill="rgba(182, 129, 48, 0.11)"/>'
            )

        parts.append(
            f'<rect x="{cx - bw - 2:.1f}" y="{inc_y:.1f}" width="{bw}" height="{max(inc_h, 2):.1f}" '
            'rx="3.5" fill="#1B7B60" opacity="0.88"/>'
        )
        opacity = '0.90' if not positive else '0.75'
        parts.append(
            f'<rect x="{cx + 2:.1f}" y="{exp_y:.1f}" width="{bw}" height="{max(exp_h, 2):.1f}" '
            f'rx="3.5" fill="#C15145" opacity="{opacity}"/>'
        )
        lbl_fill = '#1E1D1A' if item.get('is_current') else '#5E5A52'
        lbl_wt = '700' if item.get('is_current') else '500'
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 8}" text-anchor="middle" '
            f'font-size="11.5" font-weight="{lbl_wt}" fill="{lbl_fill}">{item["label"]}</text>'
        )

    if len(trend_pts) >= 2:
        d = [f'M {trend_pts[0][0]:.1f} {trend_pts[0][1]:.1f}']
        for i in range(len(trend_pts) - 1):
            x1, y1 = trend_pts[i]
            x2, y2 = trend_pts[i + 1]
            mx = (x1 + x2) / 2
            d.append(f'C {mx:.1f} {y1:.1f}, {mx:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}')
        parts.append(
            f'<path d="{" ".join(d)}" fill="none" stroke="#B68130" stroke-width="2.2" stroke-linecap="round"/>'
        )
        for i, (px, py) in enumerate(trend_pts):
            r = '4' if series[i].get('is_current') else '2.8'
            parts.append(
                f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r}" fill="#F2EFE9" stroke="#B68130" stroke-width="2"/>'
            )

    if turn_idx is not None and turn_idx < len(trend_pts):
        tx, ty = trend_pts[turn_idx]
        bx = max(pad_l, min(tx - 60, width - pad_r - 134))
        by = max(4.0, ty - 28)
        m_lbl = series[turn_idx]['label']
        parts.append(
            f'<g transform="translate({bx:.1f}, {by:.1f})">'
            '<rect width="132" height="22" rx="6" fill="#222428"/>'
            f'<text x="66" y="14.5" text-anchor="middle" font-size="10.5" font-weight="600" fill="#F3F0EA">{m_lbl}: saldo no azul</text>'
            '</g>'
        )

    svg = (
        f'<svg class="proj-svg" viewBox="0 0 {width} {height}" role="img" '
        'aria-label="Gráfico de entradas e saídas por mês">'
        + ''.join(parts)
        + '</svg>'
    )
    return mark_safe(svg)
