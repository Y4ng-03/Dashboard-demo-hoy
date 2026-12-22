"""
charts.py — Componentes Plotly reutilizables al estilo Reliabytics.
Paleta oscura (#0E1117 background, verde #00C49A, rojo #FF4B4B, amarillo #FFD166).
"""

from __future__ import annotations

import importlib
from typing import Any, Optional

go: Any = None
px: Any = None
pd: Any = None
try:
    go = importlib.import_module("plotly.graph_objects")
    px = importlib.import_module("plotly.express")
    pd = importlib.import_module("pandas")
except ImportError:
    go = None
    px = None
    pd = None

# ── Paleta de colores ────────────────────────────────────────────────────────
BG        = "#0E1117"
CARD_BG   = "#1C1F2B"
OK_COLOR  = "#00C49A"
NOK_COLOR = "#FF4B4B"
WARN_COLOR= "#FFD166"
TEXT      = "#E8EAED"
GRID      = "#2A2D3E"

PLOTLY_LAYOUT = dict(
    paper_bgcolor=BG,
    plot_bgcolor=CARD_BG,
    font=dict(color=TEXT, family="Inter, sans-serif"),
    margin=dict(l=16, r=16, t=36, b=16),
    xaxis=dict(gridcolor=GRID, zeroline=False),
    yaxis=dict(gridcolor=GRID, zeroline=False),
)


def gauge_fill_rate(fill_rate: float) -> Any:
    """Indicador tipo tacómetro para Fill Rate %."""
    color = OK_COLOR if fill_rate >= 95 else (WARN_COLOR if fill_rate >= 90 else NOK_COLOR)
    fig = go.Figure(go.Indicator(
        mode="gauge+number+delta",
        value=fill_rate,
        delta={"reference": 95.0, "valueformat": ".2f",
               "increasing": {"color": OK_COLOR}, "decreasing": {"color": NOK_COLOR}},
        number={"suffix": "%", "font": {"size": 42, "color": color}},
        title={"text": "Fill Rate", "font": {"size": 16, "color": TEXT}},
        gauge={
            "axis": {"range": [80, 100], "tickwidth": 1, "tickcolor": TEXT,
                     "tickfont": {"color": TEXT}},
            "bar": {"color": color, "thickness": 0.3},
            "bgcolor": CARD_BG,
            "borderwidth": 0,
            "steps": [
                {"range": [80, 90], "color": "#2a1a1a"},
                {"range": [90, 95], "color": "#2a2500"},
                {"range": [95, 100], "color": "#0a2a22"},
            ],
            "threshold": {
                "line": {"color": WARN_COLOR, "width": 3},
                "thickness": 0.8,
                "value": 95,
            },
        },
    ))
    fig.update_layout(**PLOTLY_LAYOUT, height=260)
    return fig


def gauge_cadencia(cadencia: float, max_linea: float = 25) -> Any:
    """Tacómetro de cadencia (paquetes/min)."""
    pct = min(cadencia / max_linea, 1.0) * 100
    color = OK_COLOR if pct >= 70 else (WARN_COLOR if pct >= 40 else NOK_COLOR)
    fig = go.Figure(go.Indicator(
        mode="gauge+number",
        value=cadencia,
        number={"suffix": " u/min", "font": {"size": 36, "color": color}},
        title={"text": "Cadencia Línea 4", "font": {"size": 16, "color": TEXT}},
        gauge={
            "axis": {"range": [0, max_linea], "tickwidth": 1, "tickcolor": TEXT,
                     "tickfont": {"color": TEXT}},
            "bar": {"color": color, "thickness": 0.3},
            "bgcolor": CARD_BG,
            "borderwidth": 0,
            "steps": [
                {"range": [0, max_linea * 0.4],  "color": "#2a1a1a"},
                {"range": [max_linea * 0.4, max_linea * 0.7], "color": "#2a2500"},
                {"range": [max_linea * 0.7, max_linea],       "color": "#0a2a22"},
            ],
        },
    ))
    fig.update_layout(**PLOTLY_LAYOUT, height=260)
    return fig


def chart_serie_temporal(serie: Any) -> Any:
    """
    Gráfico de barras apiladas OK/NOK en el tiempo.
    serie: lista de {intervalo|t, ok, nok} o dict con clave "serie"
    """
    if isinstance(serie, dict):
        serie = serie.get("serie", [])
    if not serie:
        fig = go.Figure()
        fig.update_layout(**PLOTLY_LAYOUT, height=280,
                          title=dict(text="Producción en el tiempo", font=dict(color=TEXT)))
        return fig

    df = pd.DataFrame(serie)
    t_col = "intervalo" if "intervalo" in df.columns else ("t" if "t" in df.columns else None)
    if not t_col:
        fig = go.Figure()
        fig.update_layout(**PLOTLY_LAYOUT, height=280,
                          title=dict(text="Producción en el tiempo", font=dict(color=TEXT)))
        return fig
    df["intervalo"] = pd.to_datetime(df[t_col])

    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=df["intervalo"], y=df["ok"],
        name="Conforme", marker_color=OK_COLOR, opacity=0.9,
    ))
    fig.add_trace(go.Bar(
        x=df["intervalo"], y=df["nok"],
        name="Rechazo", marker_color=NOK_COLOR, opacity=0.9,
    ))
    fig.update_layout(
        **PLOTLY_LAYOUT,
        barmode="stack",
        height=280,
        title=dict(text="Producción por intervalo (OK vs NOK)", font=dict(color=TEXT, size=14)),
        legend=dict(orientation="h", y=1.1, font=dict(color=TEXT)),
    )
    return fig


def chart_causas_nok(causas: dict) -> Any:
    """Diagrama de barras horizontal con causas de rechazo (Pareto)."""
    if not causas:
        fig = go.Figure()
        fig.update_layout(**PLOTLY_LAYOUT, height=260,
                          title=dict(text="Causas de Rechazo", font=dict(color=TEXT)))
        return fig

    causas_ord = dict(sorted(causas.items(), key=lambda x: x[1]))
    labels = [k.replace("_", " ") for k in causas_ord.keys()]
    values = list(causas_ord.values())

    colors = [NOK_COLOR if v == max(values) else WARN_COLOR for v in values]

    fig = go.Figure(go.Bar(
        x=values, y=labels,
        orientation="h",
        marker_color=colors,
        text=values,
        textposition="outside",
        textfont=dict(color=TEXT),
    ))
    fig.update_layout(
        **PLOTLY_LAYOUT,
        height=260,
        title=dict(text="Causas de Rechazo (NOK)", font=dict(color=TEXT, size=14)),
        xaxis=dict(gridcolor=GRID, zeroline=False, title=""),
        yaxis=dict(gridcolor=GRID, zeroline=False),
    )
    return fig


def chart_acumulado(serie: Any) -> Any:
    """Línea de producción conforme acumulada en el turno."""
    if isinstance(serie, dict):
        serie = serie.get("serie", [])
    if not serie:
        fig = go.Figure()
        fig.update_layout(**PLOTLY_LAYOUT, height=220,
                          title=dict(text="Acumulado Conforme", font=dict(color=TEXT)))
        return fig

    df = pd.DataFrame(serie)
    t_col = "intervalo" if "intervalo" in df.columns else ("t" if "t" in df.columns else None)
    if not t_col:
        fig = go.Figure()
        fig.update_layout(**PLOTLY_LAYOUT, height=220,
                          title=dict(text="Acumulado Conforme", font=dict(color=TEXT)))
        return fig
    df["intervalo"] = pd.to_datetime(df[t_col])
    df = df.sort_values("intervalo")
    df["ok_acum"] = df["ok"].cumsum()
    df["total_acum"] = (df["ok"] + df["nok"]).cumsum()

    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=df["intervalo"], y=df["total_acum"],
        name="Total", line=dict(color=GRID, width=2, dash="dot"),
        fill=None,
    ))
    fig.add_trace(go.Scatter(
        x=df["intervalo"], y=df["ok_acum"],
        name="Conforme", line=dict(color=OK_COLOR, width=3),
        fill="tozeroy", fillcolor="rgba(0,196,154,0.08)",
    ))
    fig.update_layout(
        **PLOTLY_LAYOUT,
        height=220,
        title=dict(text="Acumulado Conforme vs Total", font=dict(color=TEXT, size=14)),
        legend=dict(orientation="h", y=1.1, font=dict(color=TEXT)),
    )
    return fig


def chart_acumulado_predictivo(
    serie: Any,
    meta: float = 2880,
    cadencia_nom_hora: float = 360,
    duracion_turno_h: float = 8.5
) -> Any:
    """
    Gráfico de Analítica Predictiva:
    1. Producción Real Acumulada (conforme).
    2. Línea Base (meta esperada a cadencia nominal continua).
    3. Proyección Predictiva a cierre de turno = Real actual + (Nominal * Horas restantes).
    """
    if isinstance(serie, dict):
        serie = serie.get("serie", [])
    fig = go.Figure()
    if not serie:
        fig.update_layout(**PLOTLY_LAYOUT, height=240,
                          title=dict(text="Analítica Predictiva: Producción vs Meta", font=dict(color=TEXT)))
        return fig

    df = pd.DataFrame(serie)
    t_col = "t" if "t" in df.columns else ("intervalo" if "intervalo" in df.columns else None)
    if not t_col:
        return chart_acumulado(serie)

    df["dt"] = pd.to_datetime(df[t_col])
    df = df.sort_values("dt")
    if "ok_acum" not in df.columns:
        df["ok_acum"] = df.get("ok", 0).cumsum()

    # Traza 1: Real Acumulado
    fig.add_trace(go.Scatter(
        x=df["dt"], y=df["ok_acum"],
        name="Real Acumulado", line=dict(color=OK_COLOR, width=3),
        fill="tozeroy", fillcolor="rgba(0,196,154,0.08)",
        mode="lines+markers"
    ))

    # Traza 2: Línea Base Oficial
    if len(df) > 0:
        t_ini = df["dt"].iloc[0]
        t_fin = t_ini + pd.Timedelta(hours=duracion_turno_h)
        fig.add_trace(go.Scatter(
            x=[t_ini, t_fin], y=[0, meta],
            name="Línea Base (Plan)",
            line=dict(color=WARN_COLOR, width=2, dash="dash"),
            mode="lines"
        ))

        # Traza 3: Proyección Predictiva desde último corte a fin de turno
        ultimo_t = df["dt"].iloc[-1]
        ultimo_acum = df["ok_acum"].iloc[-1]
        h_rest = max(0.0, (t_fin - ultimo_t).total_seconds() / 3600.0)
        proy_fin = ultimo_acum + (cadencia_nom_hora * h_rest)

        fig.add_trace(go.Scatter(
            x=[ultimo_t, t_fin], y=[ultimo_acum, proy_fin],
            name="Proyección Predictiva",
            line=dict(color="#A855F7", width=2.5, dash="dot"),
            mode="lines+markers"
        ))

    fig.update_layout(
        **PLOTLY_LAYOUT,
        height=240,
        title=dict(text="Analítica Predictiva: Real vs Línea Base vs Proyección", font=dict(color=TEXT, size=14)),
        legend=dict(orientation="h", y=1.12, font=dict(color=TEXT)),
    )
    return fig
