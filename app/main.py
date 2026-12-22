"""
main.py — Dashboard principal Dashboard 4.0 · Línea 4 Empresas Polar
Estética oscura al estilo Reliabytics: KPIs, tacómetros, series temporales.

Ejecutar:
    streamlit run app/main.py
"""

import importlib
import sys
import os
# Agrega el directorio app al path para que los imports locales funcionen
sys.path.insert(0, os.path.dirname(__file__))

import time
from datetime import datetime
from typing import Any

st: Any = None
try:
    st = importlib.import_module("streamlit")
except ImportError:
    st = None

from db import init_db, get_kpis, get_serie_temporal
from charts import (
    gauge_fill_rate,
    gauge_cadencia,
    chart_serie_temporal,
    chart_causas_nok,
    chart_acumulado,
)

def render_streamlit_app():
    if st is None:
        return

    # ── Configuración de la página ───────────────────────────────────────────
    st.set_page_config(
        page_title="Dashboard 4.0 · Línea 4",
        page_icon="🏭",
        layout="wide",
        initial_sidebar_state="expanded",
    )

    # ── CSS global (tema oscuro Reliabytics) ─────────────────────────────────
    st.markdown("""
    <style>
        .stApp { background-color: #0E1117; }
        [data-testid="stSidebar"] { background-color: #1C1F2B; }
        .kpi-card {
            background-color: #1C1F2B;
            border-radius: 12px;
            padding: 18px 20px;
            text-align: center;
            border: 1px solid #2A2D3E;
            height: 110px;
            display: flex;
            flex-direction: column;
            justify-content: center;
        }
        .kpi-label {
            color: #8B90A0;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 1.2px;
            text-transform: uppercase;
            margin-bottom: 6px;
        }
        .kpi-value { font-size: 34px; font-weight: 700; line-height: 1; }
        .kpi-sub { color: #8B90A0; font-size: 11px; margin-top: 4px; }
        .color-ok   { color: #00C49A; }
        .color-nok  { color: #FF4B4B; }
        .color-warn { color: #FFD166; }
        .color-blue { color: #4ECDC4; }
        .color-white{ color: #E8EAED; }
        #MainMenu, footer { visibility: hidden; }
        .dash-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 0 0 16px 0;
            border-bottom: 1px solid #2A2D3E;
            margin-bottom: 20px;
        }
        .dash-title { color: #E8EAED; font-size: 22px; font-weight: 700; }
        .dash-subtitle { color: #8B90A0; font-size: 13px; }
        .badge-live {
            background: #00C49A22;
            border: 1px solid #00C49A;
            color: #00C49A;
            padding: 4px 12px;
            border-radius: 20px;
            font-size: 12px;
            font-weight: 600;
        }
        .divider { border: none; border-top: 1px solid #2A2D3E; margin: 16px 0; }
    </style>
    """, unsafe_allow_html=True)

    init_db()

    with st.sidebar:
        st.markdown("""
        <div style='text-align:center; padding: 12px 0 20px'>
            <div style='font-size:28px'>🏭</div>
            <div style='color:#E8EAED; font-size:16px; font-weight:700'>Dashboard 4.0</div>
            <div style='color:#8B90A0; font-size:12px'>Línea 4 · Empresas Polar</div>
        </div>
        """, unsafe_allow_html=True)
        st.markdown('<hr class="divider">', unsafe_allow_html=True)
        st.markdown("**⚙️ Configuración**")
        ventana = st.selectbox(
            "Ventana de tiempo",
            options=[15, 30, 60, 120, 240, 480],
            index=2,
            format_func=lambda x: f"Últimos {x} min",
        )
        linea = st.selectbox("Línea", ["L4"], index=0)
        max_cadencia = st.number_input("Velocidad máxima línea (u/min)", value=25, min_value=1, max_value=100)
        auto_refresh = st.toggle("Auto-refresh (5s)", value=True)
        st.markdown('<hr class="divider">', unsafe_allow_html=True)
        st.markdown("**📡 Conexión cámara**")
        st.text_input("IP Cámara", value="10.0.0.55")
        st.number_input("Puerto TCP", value=2351, min_value=1, max_value=65535)
        st.caption("PC Gateway: 10.0.0.58")
        st.markdown('<hr class="divider">', unsafe_allow_html=True)
        st.caption("v1.0.0 · Dashboard 4.0")

    ahora = datetime.now().strftime("%d/%m/%Y  %H:%M:%S")
    st.markdown(f"""
    <div class="dash-header">
        <div>
            <div class="dash-title">🏭 Monitor de Producción · Línea 4</div>
            <div class="dash-subtitle">Cámara Baumer VeriSens XF200 &nbsp;|&nbsp; {ahora} &nbsp;|&nbsp; {ventana} min ventana</div>
        </div>
        <div class="badge-live">● EN VIVO</div>
    </div>
    """, unsafe_allow_html=True)

    kpis  = get_kpis(ventana, linea)
    serie_res = get_serie_temporal(ventana, linea)
    serie: list[dict] = serie_res.get("serie", []) if isinstance(serie_res, dict) else list(serie_res or [])

    fill_rate = kpis["fill_rate"]
    merma     = kpis["merma"]
    total     = kpis["total"]
    conformes = kpis["conformes"]
    rechazos  = kpis["rechazos"]
    cadencia  = kpis["cadencia"]
    causas    = kpis["causas_nok"]

    st.markdown("#### 📊 Indicadores Clave")
    c1, c2, c3, c4, c5 = st.columns(5)
    fill_color = "ok" if fill_rate >= 95 else ("warn" if fill_rate >= 90 else "nok")
    merma_color = "ok" if merma <= 5 else ("warn" if merma <= 10 else "nok")

    with c1:
        st.markdown(f"""
        <div class="kpi-card">
            <div class="kpi-label">Fill Rate</div>
            <div class="kpi-value color-{fill_color}">{fill_rate:.1f}%</div>
            <div class="kpi-sub">Meta ≥ 95.0%</div>
        </div>""", unsafe_allow_html=True)
    with c2:
        st.markdown(f"""
        <div class="kpi-card">
            <div class="kpi-label">Merma / Rechazo</div>
            <div class="kpi-value color-{merma_color}">{merma:.1f}%</div>
            <div class="kpi-sub">Meta ≤ 5.0%</div>
        </div>""", unsafe_allow_html=True)
    with c3:
        st.markdown(f"""
        <div class="kpi-card">
            <div class="kpi-label">Total Inspeccionado</div>
            <div class="kpi-value color-white">{total:,}</div>
            <div class="kpi-sub">últimos {ventana} min</div>
        </div>""", unsafe_allow_html=True)
    with c4:
        st.markdown(f"""
        <div class="kpi-card">
            <div class="kpi-label">Conformes</div>
            <div class="kpi-value color-ok">{conformes:,}</div>
            <div class="kpi-sub">✓ OK</div>
        </div>""", unsafe_allow_html=True)
    with c5:
        st.markdown(f"""
        <div class="kpi-card">
            <div class="kpi-label">Rechazos</div>
            <div class="kpi-value color-nok">{rechazos:,}</div>
            <div class="kpi-sub">✗ NOK</div>
        </div>""", unsafe_allow_html=True)

    st.markdown("<br>", unsafe_allow_html=True)
    col_g1, col_g2, col_g3 = st.columns([1, 1, 2])
    with col_g1:
        st.plotly_chart(gauge_fill_rate(fill_rate), use_container_width=True, config={"displayModeBar": False})
    with col_g2:
        st.plotly_chart(gauge_cadencia(cadencia, max_cadencia), use_container_width=True, config={"displayModeBar": False})
    with col_g3:
        st.plotly_chart(chart_causas_nok(causas), use_container_width=True, config={"displayModeBar": False})

    st.plotly_chart(chart_serie_temporal(serie), use_container_width=True, config={"displayModeBar": False})
    st.plotly_chart(chart_acumulado(serie), use_container_width=True, config={"displayModeBar": False})

    if auto_refresh:
        time.sleep(5)
        st.rerun()


if st is not None:
    render_streamlit_app()
