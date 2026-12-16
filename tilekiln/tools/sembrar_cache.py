#!/usr/bin/env python3
"""Precarga (siembra) la caché de Tilekiln del modo live para España hasta un zoom.

Tilekiln 0.2.1 trae «tilekiln generate tiles», pero pinta las teselas de una en una
y, si se corta, no sabe por dónde iba. Este script usa las mismas piezas de Tilekiln
(Kiln para pintar y el mismo formato que Storage: gzip en tilekiln."<id>_z<z>"), pero:
  - en paralelo (--workers procesos, cada uno con su conexión);
  - salta las teselas que ya están en la caché: si se corta, se relanza igual y sigue;
  - va zoom a zoom y, al acabar cada uno, dice cuánto ocupa y cuánto ocuparía el siguiente.

Qué teselas se siembran:
  z0-z10   todas las de la caja de España (península, Baleares, Ceuta, Melilla y Canarias);
  z11+     solo las que caen sobre tierra: hijas de las teselas z11 que tocan tierra_firme_pol.
El resto (mar abierto, Portugal, Francia...) no se siembra: el servicio live las pinta y
guarda la primera vez que alguien las pide.

  ../.venv/bin/python sembrar_cache.py --contar                 # cuántas teselas por zoom (no pinta)
  ../.venv/bin/python sembrar_cache.py --zmax 13                # primero hasta z13 y mirar tamaños
  ../.venv/bin/python sembrar_cache.py --zmax 15 --workers 8    # hasta z15 (continúa lo ya hecho)

Requisitos: la caché tiene que existir (tilekiln_servicio.sh cache-init) y usar la MISMA
configuración que el servicio (por defecto, igual que tilekiln_servicio.sh: config_rapido.yaml
si existe, si no config.yaml). Si se recargan capas: cache-clear y volver a sembrar.
"""
from __future__ import annotations

import argparse
import gzip
import math
import multiprocessing as mp
import sys
import time
from pathlib import Path

import run_pipeline_sql as rp  # noqa: F401  (carga tilekiln/.env en el entorno: PG*, PGOPTIONS)
import psycopg
import tilekiln
from tilekiln.kiln import Kiln
from tilekiln.tile import Tile

ROOT = Path(__file__).resolve().parent.parent
# (oeste, sur, este, norte) en grados
ZONAS = {
    "península, Baleares, Ceuta y Melilla": (-9.6, 35.1, 4.6, 44.0),
    "Canarias": (-18.4, 27.5, -13.2, 29.6),
}
Z_FILTRO = 11
TABLAS_TIERRA = ("mc_servicio_nacional.tierra_firme_pol_g11", "mc_servicio_nacional.tierra_firme_pol")
LOTE = 50  # teselas por tarea


def xy(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return min(max(x, 0), n - 1), min(max(y, 0), n - 1)


def rangos(z: int):
    for oeste, sur, este, norte in ZONAS.values():
        x0, y0 = xy(oeste, norte, z)
        x1, y1 = xy(este, sur, z)
        yield x0, x1, y0, y1


def teselas_caja(z: int) -> set[tuple[int, int]]:
    return {(x, y) for x0, x1, y0, y1 in rangos(z) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}


def tierra_z_filtro(cur) -> set[tuple[int, int]] | None:
    for tabla in TABLAS_TIERRA:
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (tabla,))
        if cur.fetchone()[0]:
            break
    else:
        print("AVISO: no hay tabla de tierra firme; se siembra la caja entera (incluye mar)")
        return None
    t0 = time.monotonic()
    tierra: set[tuple[int, int]] = set()
    for x0, x1, y0, y1 in rangos(Z_FILTRO):
        cur.execute(
            f"""SELECT x, y FROM generate_series(%s::int, %s::int) x, generate_series(%s::int, %s::int) y
                 WHERE EXISTS (SELECT 1 FROM {tabla} g
                                WHERE g.the_geom && ST_TileEnvelope(%s::int, x, y)
                                  AND ST_Intersects(g.the_geom, ST_TileEnvelope(%s::int, x, y)))""",
            (x0, x1, y0, y1, Z_FILTRO, Z_FILTRO),
        )
        tierra |= set(cur.fetchall())
    print(f"Filtro de tierra: {len(tierra):,} teselas z{Z_FILTRO} tocan {tabla} "
          f"({time.monotonic() - t0:.0f} s)")
    return tierra


def teselas(z: int, tierra) -> set[tuple[int, int]]:
    if z < Z_FILTRO or tierra is None:
        return teselas_caja(z)
    f = 2 ** (z - Z_FILTRO)
    return {(x * f + i, y * f + j) for x, y in tierra for i in range(f) for j in range(f)}


def tabla_cache(cfg, z: int) -> str:
    return f'"tilekiln"."{cfg.id}_z{z}"'


def en_cache(cur, cfg, z: int) -> set[tuple[int, int]]:
    cur.execute(f"SELECT x, y FROM {tabla_cache(cfg, z)}")
    return set(cur.fetchall())


def tamano_cache(cur, cfg, z: int) -> tuple[int, int]:
    cur.execute(f"SELECT count(*), coalesce(sum(length(tile)), 0) FROM {tabla_cache(cfg, z)}")
    n, b = cur.fetchone()
    return n, int(b)


# ---------------------------------------------------------------------------
# Procesos de trabajo: cada uno con su conexión para pintar y otra para guardar
# ---------------------------------------------------------------------------
_w: dict = {}


def _conectar() -> None:
    gen = psycopg.connect(autocommit=True)  # PG* y PGOPTIONS del entorno (.env)
    # Como en el servicio: sin workers paralelos por consulta (muchas consultas cortas a la vez)
    gen.execute("SET max_parallel_workers_per_gather = 0")
    _w["gen"] = gen
    _w["kiln"] = Kiln(_w["cfg"], gen)
    _w["st"] = psycopg.connect(autocommit=True)


def _iniciar(config_path: str) -> None:
    _w["cfg"] = tilekiln.load_config(config_path)
    _conectar()


def _rota(conn) -> bool:
    return conn.closed or getattr(conn, "broken", False)


def pintar(tarea: tuple[int, list[tuple[int, int]]]) -> tuple[int, int, int, str]:
    z, xys = tarea
    tabla = tabla_cache(_w["cfg"], z)
    n = b = errores = 0
    primer_error = ""
    for x, y in xys:
        try:
            if _rota(_w["gen"]) or _rota(_w["st"]):
                _conectar()
            mvt = _w["kiln"].render(Tile(z, x, y))
            datos = gzip.compress(mvt, mtime=0)  # mismo formato que tilekiln.storage
            _w["st"].execute(
                f"""INSERT INTO {tabla} (z, x, y, tile) VALUES (%s::smallint, %s::int, %s::int, %s)
                    ON CONFLICT (z, x, y) DO UPDATE SET tile = EXCLUDED.tile""",
                (z, x, y, datos),
            )
            n += 1
            b += len(datos)
        except Exception as e:  # noqa: BLE001 — se apunta y se sigue con la siguiente
            errores += 1
            if not primer_error:
                primer_error = f"{z}/{x}/{y}: {str(e).strip().splitlines()[0][:200]}"
    return n, b, errores, primer_error


def fmt_t(s: float) -> str:
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m{s % 60:02d}s"


def main() -> None:
    config_def = ROOT / "config_rapido.yaml"
    if not config_def.exists():
        config_def = ROOT / "config.yaml"
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", type=Path, default=config_def,
                    help=f"la misma que usa el servicio (por defecto {config_def.name})")
    ap.add_argument("--zmin", type=int, default=0)
    ap.add_argument("--zmax", type=int, default=15)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--contar", action="store_true", help="solo cuenta teselas (total y pendientes), no pinta")
    ap.add_argument("--rehacer", action="store_true", help="vuelve a pintar también las que ya están en caché")
    args = ap.parse_args()

    cfg = tilekiln.load_config(str(args.config))
    if args.zmin < cfg.minzoom or args.zmax > cfg.maxzoom or args.zmin > args.zmax:
        sys.exit(f"Zooms fuera de rango: la config {args.config.name} va de z{cfg.minzoom} a z{cfg.maxzoom}")

    conn = psycopg.connect(autocommit=True)
    cur = conn.cursor()
    cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f'tilekiln."{cfg.id}"',))
    if not cur.fetchone()[0]:
        sys.exit(f'No existe la caché tilekiln."{cfg.id}" para {args.config.name}: '
                 "antes, tools/tilekiln_servicio.sh cache-init (con la misma config)")
    print(f"Config {args.config.name} · caché tilekiln.\"{cfg.id}\" · z{args.zmin}-z{args.zmax} · "
          f"{args.workers} workers")

    tierra = tierra_z_filtro(cur) if args.zmax >= Z_FILTRO else None
    plan = []
    for z in range(args.zmin, args.zmax + 1):
        todas = teselas(z, tierra)
        hechas = set() if args.rehacer else en_cache(cur, cfg, z) & todas
        plan.append((z, todas, sorted(todas - hechas)))  # ordenadas: vecinas juntas (caché de la BD)

    print(f"\n{'zoom':>4} {'teselas':>11} {'en caché':>11} {'pendientes':>11}")
    for z, todas, pend in plan:
        print(f"{z:>4} {len(todas):>11,} {len(todas) - len(pend):>11,} {len(pend):>11,}")
    print(f"{'total':>4} {sum(len(t) for _, t, _ in plan):>11,} "
          f"{sum(len(t) - len(p) for _, t, p in plan):>11,} {sum(len(p) for _, _, p in plan):>11,}")
    if args.contar:
        return

    t_ini = time.monotonic()
    with mp.Pool(args.workers, initializer=_iniciar, initargs=(str(args.config),)) as pool:
        for i, (z, todas, pend) in enumerate(plan):
            if not pend:
                continue
            print(f"\n== z{z}: {len(pend):,} teselas", flush=True)
            tareas = [(z, pend[k:k + LOTE]) for k in range(0, len(pend), LOTE)]
            t0 = ult = time.monotonic()
            hechas = errores = 0
            for n, b, e, err in pool.imap_unordered(pintar, tareas):
                hechas += n + e
                errores += e
                if err and errores == e:  # el primer error de este zoom
                    print(f"   ERROR {err}", flush=True)
                ahora = time.monotonic()
                if ahora - ult >= 30 or hechas == len(pend):
                    ult = ahora
                    vel = hechas / max(ahora - t0, 1e-6)
                    print(f"   z{z} {hechas:,}/{len(pend):,} ({100 * hechas / len(pend):.0f} %) · "
                          f"{vel:,.1f} teselas/s · quedan {fmt_t((len(pend) - hechas) / max(vel, 1e-6))}"
                          + (f" · {errores:,} errores" if errores else ""), flush=True)
            n_z, b_z = tamano_cache(cur, cfg, z)
            media = b_z / n_z if n_z else 0
            print(f"   z{z} terminado en {fmt_t(time.monotonic() - t0)}: {n_z:,} teselas en caché, "
                  f"{b_z / 1024**3:,.2f} GB (media {media / 1024:,.1f} KB)"
                  + (f" · {errores:,} con error (se reintentan al relanzar)" if errores else ""), flush=True)
            if i + 1 < len(plan) and media:
                z2, todas2, _ = plan[i + 1]
                print(f"   z{z2} tendrá {len(todas2):,} teselas: si pesan como estas, ~"
                      f"{len(todas2) * media / 1024**3:,.1f} GB", flush=True)
    print(f"\nFin en {fmt_t(time.monotonic() - t_ini)}")
    conn.close()


if __name__ == "__main__":
    main()
