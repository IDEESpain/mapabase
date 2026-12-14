#!/usr/bin/env python3
"""Inventario de capas: qué hay cargado, cuánto ocupa y cuánto ocupará lo que falta.

Cruza los FGB de productores (DatosProcesados/productores) con lo que hay en la BD
(esquemas mc_*) y estima el espacio de las capas pendientes.

  ../.venv/bin/python inventario_capas.py --datos-base /var/MVT_MapaBaseXYZ/DatosProcesados
  ../.venv/bin/python inventario_capas.py --datos-base ... --libre-gb 60 --csv inventario.csv

Cómo se estima una capa pendiente (MB de FGB: N nacional, R CCAA, L municipios):
  productores        (N + R + L) · k        todos los FGB, con sus índices
  servicio nacional   N · k                 (+ 50 % si tiene tablas generalizadas _g8/_g11)
  servicio regional   N · k  si hay algún FGB de CCAA (mosaico completo); si no, es una vista (0)
  servicio local      N · k  si hay algún FGB municipal; si no, vista (0)
  mc_generados       (R + L) · 1,5 · k      se vacía al final en capas «pesadas», pero ocupa
                                            durante el proceso (columna «pico»)
k = MB en BD por MB de FGB. Se calibra con las capas ya cargadas del mismo tipo
(pto/lin/pol); si no hay ninguna, se usan valores prudentes (pto 2,5 · lin 1,5 · pol 1,4).
La validación (estimado vs real de las capas cargadas) sale al final del informe.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import statistics
from collections import defaultdict
from pathlib import Path

import run_pipeline_sql as rp  # carga tilekiln/.env
from tandas import todas_las_tandas

K_DEFECTO = {"pto": 2.5, "lin": 1.5, "pol": 1.4}
CARPETAS = {"nacional": ("nacional", re.compile(r"^00$")),
            "regional": ("com_aut", re.compile(r"^\d{2}$")),
            "local": ("municipios", re.compile(r"^\d{5}$"))}
MB = 1024 * 1024


def tipo_capa(capa: str) -> str:
    return capa.rsplit("_", 1)[-1] if capa.rsplit("_", 1)[-1] in K_DEFECTO else "pol"


def escanear_fgb(datos_base: Path, capas: set[str]) -> tuple[dict, list[str]]:
    """{capa: {nivel: [n_ficheros, bytes]}} recorriendo cada carpeta una sola vez."""
    fgb: dict = defaultdict(lambda: {n: [0, 0] for n in CARPETAS})
    ignoradas: list[str] = []
    prod = datos_base / "productores"
    for nivel, (carpeta, patron) in CARPETAS.items():
        raiz = prod / carpeta
        if not raiz.is_dir():
            continue
        with os.scandir(raiz) as it:
            for d in it:
                if not d.is_dir():
                    continue
                if not patron.match(d.name):
                    ignoradas.append(f"{carpeta}/{d.name}")
                    continue
                with os.scandir(d.path) as fich:
                    for f in fich:
                        if f.name.endswith(".fgb") and f.is_file():
                            capa = f.name[:-4]
                            if capa in capas:
                                fgb[capa][nivel][0] += 1
                                fgb[capa][nivel][1] += f.stat().st_size
    return fgb, ignoradas


def tamanos_bd(cur, capas: set[str]) -> dict:
    """{capa: {componente: bytes}} con componente productores/generados/nacional/gen/regional/local."""
    cur.execute(
        """SELECT n.nspname, c.relname, pg_total_relation_size(c.oid)
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('mc_productores', 'mc_generados', 'mc_servicio_nacional',
                                'mc_servicio_regional', 'mc_servicio_local')
              AND c.relkind = 'r'"""
    )
    out: dict = defaultdict(lambda: defaultdict(int))
    for esq, rel, size in cur.fetchall():
        if esq == "mc_productores":
            capa, comp = re.sub(r"_(local|regional|nacional)$", "", rel), "productores"
        elif esq == "mc_generados":
            capa, comp = rel, "generados"
        elif esq == "mc_servicio_nacional" and re.search(r"_g\d+$", rel):
            capa, comp = re.sub(r"_g\d+$", "", rel), "gen"
        else:
            capa, comp = rel, esq.replace("mc_servicio_", "")
        if capa in capas:
            out[capa][comp] += size
    return out


def estado_capas(cur) -> dict[str, str]:
    cur.execute("SELECT to_regclass('mc_meta.run_log') IS NOT NULL")
    if not cur.fetchone()[0]:
        return {}
    cur.execute(
        """SELECT DISTINCT ON (capa) capa,
                  CASE WHEN fase = 'completa' AND ok THEN 'OK'
                       WHEN fase = 'carga' AND ok THEN 'solo carga'
                       WHEN ok IS FALSE THEN 'ERROR'
                       ELSE 'en curso' END
             FROM mc_meta.run_log WHERE capa IS NOT NULL AND fase IN ('carga', 'completa')
            ORDER BY capa, (fase = 'completa') DESC, id DESC"""
    )
    return dict(cur.fetchall())


def estimar(f: dict, k: float, generaliza: bool, pesada: bool) -> tuple[float, float]:
    """(MB al terminar, MB de pico durante el proceso)."""
    n, r, l = (f[x][1] / MB for x in ("nacional", "regional", "local"))
    final = (n + r + l) * k + n * k * (1.5 if generaliza else 1.0)
    final += n * k if f["regional"][0] else 0
    final += n * k if f["local"][0] else 0
    generados = (r + l) * 1.5 * k
    if not pesada:
        final += generados
    return final, final + (generados if pesada else 0) + max(n, r, l) * k  # + staging del mayor FGB


def fmt(v: float) -> str:
    if not v:
        return ""
    return f"{v:,.1f}" if v < 10 else f"{v:,.0f}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("PGDATABASE", "mapabasexyz"))
    ap.add_argument("--datos-base", type=Path,
                    default=Path(os.environ.get("MC_DATOS_BASE", "/var/MVT_MapaBaseXYZ/DatosProcesados")))
    ap.add_argument("--libre-gb", type=float, default=None, help="espacio libre en el servidor de BD (GB)")
    ap.add_argument("--csv", type=Path)
    args = ap.parse_args()

    modelo = rp.cargar_modelo()
    tandas = todas_las_tandas()
    tanda_de = {c: t for t, _, cs in tandas for c in cs}
    capas = set(modelo)

    print(f"Escaneando FGB en {args.datos_base / 'productores'} …", flush=True)
    fgb, ignoradas = escanear_fgb(args.datos_base, capas)
    conn = rp.connect(args.db)
    cur = conn.cursor()
    bd = tamanos_bd(cur, capas)
    estado = estado_capas(cur)
    cur.execute("SELECT mc_meta.sugerir_perfil(c) FROM unnest(%s::text[]) c", (sorted(capas),))
    pesada = {c: p == "pesada" for c, (p,) in zip(sorted(capas), cur.fetchall())}
    cur.execute("SELECT pg_database_size(current_database())")
    tam_bd = cur.fetchone()[0]
    cur.execute(
        """SELECT n.nspname, sum(pg_total_relation_size(c.oid)) FROM pg_class c
             JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'm') AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'
            GROUP BY 1 ORDER BY 2 DESC"""
    )
    por_esquema = cur.fetchall()
    conn.close()

    # Calibración: MB en BD / MB de FGB en las capas completas
    reales: dict[str, list[float]] = defaultdict(list)
    for c in capas:
        fgb_mb = sum(v[1] for v in fgb[c].values()) / MB
        if estado.get(c) == "OK" and fgb_mb > 1 and c in bd:
            final_k1, _ = estimar(fgb[c], 1.0, bool(modelo[c].get("generalizar")), pesada[c])
            reales[tipo_capa(c)].append(sum(bd[c].values()) / MB / final_k1)
    k_tipo = {t: (statistics.median(reales[t]) if reales[t] else K_DEFECTO[t]) for t in K_DEFECTO}

    filas = []
    for t, _, cs in tandas:
        for c in cs:
            f = fgb[c]
            fgb_mb = sum(v[1] for v in f.values()) / MB
            # Tablas vacías (capas no cargadas) ocupan unos KB de índices: no cuentan
            real_mb = sum(bd[c].values()) / MB if c in bd and c in estado else 0.0
            est, pico = estimar(f, k_tipo[tipo_capa(c)], bool(modelo[c].get("generalizar")), pesada[c])
            est_mostrar = 0.0 if estado.get(c) == "OK" else est
            filas.append({
                "tanda": t, "capa": c, "estado": estado.get(c, "pendiente" if fgb_mb else "sin FGB"),
                "fgb_nac": f["nacional"][0], "fgb_ccaa": f["regional"][0], "fgb_mun": f["local"][0],
                "fgb_mb": round(fgb_mb, 1), "bd_real_mb": round(real_mb, 1),
                "bd_estimada_mb": round(est_mostrar, 1), "pico_mb": round(pico if est_mostrar else 0, 1),
                "pesada": "sí" if pesada[c] else "",
            })

    # ---- Informe
    print(f"\nBD {args.db}: {tam_bd / 1024**3:,.1f} GB en total. Por esquema:")
    for esq, size in por_esquema[:12]:
        print(f"   {esq:<24} {size / 1024**3:>8,.2f} GB")
    if ignoradas:
        print(f"\nCarpetas de productores ignoradas (no son código de territorio): {len(ignoradas)} "
              f"(p.ej. {', '.join(ignoradas[:4])})")

    cab = f"{'capa':<38} {'estado':<10} {'FGB n/c/m':>12} {'FGB MB':>9} {'BD real':>9} {'BD estim.':>10} {'pico':>9}"
    total = defaultdict(float)
    for t, desc, _ in tandas:
        fs = [x for x in filas if x["tanda"] == t]
        print(f"\n== Tanda {t}: {desc}")
        print("   " + cab)
        for x in fs:
            print(f"   {x['capa']:<38} {x['estado']:<10} "
                  f"{x['fgb_nac']:>3}/{x['fgb_ccaa']:>3}/{x['fgb_mun']:>4} {fmt(x['fgb_mb']):>9} "
                  f"{fmt(x['bd_real_mb']):>9} {fmt(x['bd_estimada_mb']):>10} {fmt(x['pico_mb']):>9}"
                  + ("  (pesada)" if x["pesada"] else ""))
        sub = {k: sum(x[k] for x in fs) for k in ("fgb_mb", "bd_real_mb", "bd_estimada_mb", "pico_mb")}
        print(f"   {'SUBTOTAL':<38} {'':<10} {'':>12} {sub['fgb_mb']:>9,.0f} {sub['bd_real_mb']:>9,.0f} "
              f"{sub['bd_estimada_mb']:>10,.0f} {sub['pico_mb']:>9,.0f}")
        for k, v in sub.items():
            total[k] += v

    print("\n== Resumen")
    hechas = sum(1 for x in filas if x["estado"] == "OK")
    pend = [x for x in filas if x["estado"] != "OK" and x["fgb_mb"]]
    sin = [x["capa"] for x in filas if x["estado"] == "sin FGB"]
    print(f"   Capas completas: {hechas} de {len(filas)} · pendientes con FGB: {len(pend)}"
          + (f" · sin FGB en productores: {len(sin)}" if sin else ""))
    print(f"   FGB de todas las capas:          {total['fgb_mb'] / 1024:>8,.2f} GB")
    print(f"   Ocupado ya por capas cargadas:   {total['bd_real_mb'] / 1024:>8,.2f} GB")
    print(f"   Estimado para lo pendiente:      {total['bd_estimada_mb'] / 1024:>8,.2f} GB "
          f"(pico de la capa más grande: {max([x['pico_mb'] for x in pend] or [0]) / 1024:,.2f} GB)")
    necesario = total["bd_estimada_mb"] / 1024 * 1.3 + max([x["pico_mb"] - x["bd_estimada_mb"] for x in pend] or [0]) / 1024
    print(f"   Recomendado tener libre:         {necesario:>8,.2f} GB (estimado + 30 % de margen + pico)")
    if args.libre_gb is not None:
        falta = necesario - args.libre_gb
        print(f"   Libre en el servidor:            {args.libre_gb:>8,.0f} GB → "
              + ("suficiente" if falta <= 0 else f"pedir ampliación de al menos {falta:,.0f} GB"))
    print("   k usado (MB BD / MB FGB): " + ", ".join(
        f"{t}={k_tipo[t]:.2f}{' (calibrado con ' + str(len(reales[t])) + ' capas)' if reales[t] else ' (por defecto)'}"
        for t in K_DEFECTO))
    if sin:
        print(f"   Sin ningún FGB en productores: {', '.join(sin[:15])}" + (f" … (+{len(sin) - 15})" if len(sin) > 15 else ""))

    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(filas[0].keys()))
            w.writeheader()
            w.writerows(filas)
        print(f"\nDetalle: {args.csv}")


if __name__ == "__main__":
    main()
