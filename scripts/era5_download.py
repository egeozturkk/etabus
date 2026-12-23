"""ERA5 saatlik nokta zaman serileri (Copernicus CDS, CC BY 4.0) — İstanbul'da birkaç nokta.

Gerekenler: ~/.cdsapirc (kullanıcının kendi anahtarı; repoya girmez) ve `.venv` içinde `cdsapi`.
Kaynak atfı: "Contains modified Copernicus Climate Change Service information [yıl]".

    .venv/bin/python scripts/era5_download.py --start 2023-01-01 --end 2026-10-08 [--points merkez]
"""
import argparse
import os
import sys

import cdsapi

POINTS = {  # Doğrudan ERA5 0,25° ızgara noktaları (servis noktayı en yakın düğüme yuvarlar)
    "merkez": (41.00, 29.00),  # Fatih, Beyoğlu, Kadıköy, Üsküdar
    "bati": (41.00, 28.75),  # Bakırköy, Küçükçekmece, Avcılar
    "beylikduzu": (41.00, 28.50),  # Beylikdüzü, Esenyurt, Büyükçekmece
    "kuzey": (41.25, 29.00),  # Sarıyer kuzeyi, Kemerburgaz
    "dogu": (41.00, 29.25),  # Ataşehir, Ümraniye, Kartal, Pendik
}
# Kar bu veri setinde yok; toplam yağış + sıcaklıktan çıkarılır.
VARIABLES = ["2m_temperature", "total_precipitation", "10m_u_component_of_wind",
             "10m_v_component_of_wind", "2m_dewpoint_temperature"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-01-01")
    ap.add_argument("--end", required=True)
    ap.add_argument("--points", default=",".join(POINTS))
    ap.add_argument("--variables", default=",".join(VARIABLES))
    ap.add_argument("--out", default="data/weather/era5")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    c = cdsapi.Client(quiet=True)
    for name in a.points.split(","):
        lat, lon = POINTS[name]
        target = os.path.join(a.out, f"{name}_{a.start}_{a.end}.zip")
        if os.path.exists(target):
            print(f"{name}: zaten var")
            continue
        print(f"{name}: istek gönderiliyor ({lat}, {lon})", flush=True)
        c.retrieve("reanalysis-era5-single-levels-timeseries", {
            "variable": a.variables.split(","),
            "location": {"latitude": lat, "longitude": lon},
            "date": [f"{a.start}/{a.end}"],
            "data_format": "csv",
        }).download(target)
        print(f"{name}: {os.path.getsize(target)} bayt → {target}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
