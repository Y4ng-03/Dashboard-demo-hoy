"""
simulator.py — Generador de datos y simulación de eventos en tiempo real
Simula la cadencia de la empaquetadora, defectos de termoencogible y paradas operativas.
Uso:
    python app/simulator.py [--rate 0.2] [--fill 96.5]
"""
import time
import random
import argparse
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(__file__))
from db import init_db, insertar_inspeccion, registrar_parada, get_lote_activo

CAUSAS_NOK = [
    "Termoencogible roto",
    "Etiqueta desplazada",
    "Envase inclinado",
    "Fill bajo",
    "Doble tapado",
    "Arruga en sellado"
]

CAUSAS_PARADA = [
    ("Atasco en túnel de vapor", "Mecánica"),
    ("Cambio de bobina film", "Insumos"),
    ("Ajuste de fotocélula", "Operativa"),
    ("Falta de vapor caldera", "Servicios"),
    ("Mantenimiento preventivo", "Mantenimiento"),
    ("Limpieza de boquillas", "Calidad")
]

def turno():
    """
    Turnos de planta Empresas Polar:
    - Turno 1: 06:00 a 14:30 (8.5 horas)
    - Turno 2: 14:30 a 22:30 (8.0 horas)
    - Total: 16.5 horas trabajadas al día
    """
    now = datetime.now()
    mins = now.hour * 60 + now.minute
    if 360 <= mins < 870:
        return "T1 (Mañana)"
    elif 870 <= mins < 1350:
        return "T2 (Tarde)"
    return "T1 (Mañana)"


def main():
    parser = argparse.ArgumentParser(description="Simulador de Cámara Baumer XF200")
    parser.add_argument("--count", type=int,   default=None, help="Número de inspecciones a simular")
    parser.add_argument("--rate",  type=float, default=0.20, help="Intervalo entre paquetes (segundos)")
    parser.add_argument("--fill",  type=float, default=96.5, help="Porcentaje de Fill Rate deseado")
    args = parser.parse_args()

    init_db()
    lote = get_lote_activo()

    print(f"\n{'='*55}")
    print(f"  SIMULADOR LÍNEA 4 · EMPRESAS POLAR")
    print(f"  Lote Activo:   [{lote.get('codigo')}] {lote.get('producto')}")
    print(f"  Fill Rate Obj: {args.fill}%")
    print(f"  Intervalo:     {args.rate} s ({round(60/args.rate, 0)} u/min nominal)")
    print(f"{'='*55}\n")

    i = 0
    next_parada = random.randint(120, 250)

    try:
        while True:
            # Generar resultado
            resultado = "OK" if random.random() < (args.fill / 100.0) else "NOK"
            causa = None if resultado == "OK" else random.choice(CAUSAS_NOK)

            insertar_inspeccion(resultado, causa, "L4", turno(), lote.get("id"))
            i += 1

            # Simular parada esporádica
            if i >= next_parada:
                dur = round(random.uniform(15, 90), 1)
                causa_parada, tipo_parada = random.choice(CAUSAS_PARADA)
                inicio = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                print(f"  [ALERTA] Parada iniciada: {causa_parada} (Duracion estimada: {dur}s)")
                # Pausa de simulación reducida para dinamismo
                sim_sleep = min(dur, 2.5)
                time.sleep(sim_sleep)

                fin = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                registrar_parada(inicio, fin, causa=causa_parada, linea="L4", turno=turno(), duracion_s=dur, tipo_parada=tipo_parada)
                print(f"  [PARADA GUARDADA] {causa_parada} ({dur}s)")

                next_parada = i + random.randint(150, 350)

            if i % 50 == 0:
                print(f"  [{datetime.now().strftime('%H:%M:%S')}] {i} inspecciones | Próxima parada estimada en #{next_parada}")

            if args.count and i >= args.count:
                break

            time.sleep(args.rate)

    except KeyboardInterrupt:
        print(f"\nSimulador detenido. {i} registros procesados.")


if __name__ == "__main__":
    main()
