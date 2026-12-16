#!/usr/bin/env python3
"""Comprueba que la BD y la máquina están listas para el pipeline y Tilekiln.

No usa el binario psql (en la 105 es demasiado antiguo para PostgreSQL 18): todo va
por psycopg2/psycopg del .venv. Lee la conexión de tilekiln/.env.

  ../.venv/bin/python comprobar_bd.py              # solo lectura: informe
  ../.venv/bin/python comprobar_bd.py --arreglar   # además pone a punto la BD:
        aplica 00_schemas + 01_funciones, limpia mc_staging, crea GiST que falten
        y hace VACUUM ANALYZE de mc_* (equivale a sql/pipeline/03_post_migracion_pg18.sql)
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

import run_pipeline_sql as rp  # carga tilekiln/.env

OK, AVISO, MAL = "OK   ", "AVISO", "MAL  "
problemas: list[str] = []
PLPGSQL_MAL = "PL/pgSQL no funciona en el servidor"
plpgsql_ok = True
paralelo_ok = True


def linea(estado: str, texto: str) -> None:
    print(f"  [{estado}] {texto}")
    if estado == MAL:
        problemas.append(texto)


def q(cur, sql, params=None):
    cur.execute(sql, params)
    return cur.fetchall()


def informe(db: str) -> None:
    conn = rp.connect(db)
    cur = conn.cursor()

    print("\n== Conexión y versiones")
    usuario, ip, pg = q(cur, "SELECT current_user, inet_server_addr()::text, current_setting('server_version')")[0]
    linea(OK, f"usuario {usuario} @ {ip} · PostgreSQL {pg} · BD {db}")
    # Cada función por separado: si una falla, se sabe cuál (y no tapa a las demás)
    def probar(sql: str):
        try:
            return q(cur, sql)[0][0], None
        except Exception as e:  # noqa: BLE001
            return None, str(e).strip().splitlines()[0]

    lib, err = probar("SELECT postgis_lib_version()")
    if lib:
        mayor_menor = tuple(int(x) for x in lib.split(".")[:2])
        geos, _ = probar("SELECT postgis_geos_version()")
        linea(OK if mayor_menor >= (3, 1) else MAL, f"PostGIS {lib} · GEOS {geos}")
    else:
        linea(MAL, f"postgis_lib_version() falla: {err}")
    full, err = probar("SELECT postgis_full_version()")
    if err:
        linea(AVISO, f"postgis_full_version() falla ({err}). Solo informativa; "
              "lo que importa es la prueba de tesela de abajo")
    elif "need upgrade" in full.lower():
        linea(AVISO, "postgis_full_version() pide actualizar: DBA → ALTER EXTENSION postgis UPDATE")
    # Lo que ejecuta Tilekiln en cada tesela
    mvt, err = probar("""SELECT length(ST_AsMVT(t.*, 'prueba', 4096, 'way', NULL)) FROM (
                           SELECT ST_AsMVTGeom(ST_Transform(ST_SetSRID(ST_MakePoint(-3.7, 40.4), 4326), 3857),
                                               ST_TileEnvelope(10, 501, 386), 4096, 64, true) AS way) t""")
    linea(OK if mvt else MAL, f"Tesela de prueba (ST_TileEnvelope + ST_AsMVT): "
          + (f"{mvt} bytes" if mvt else f"falla: {err}"))
    rec, err = probar("""SELECT ST_AsText(ST_Intersection(ST_MakeEnvelope(0,0,2,2,3857), ST_MakeEnvelope(1,1,3,3,3857)))""")
    linea(OK if rec else MAL, "Recorte geométrico (pipeline): " + ("OK" if rec else f"falla: {err}"))
    # Las funciones del pipeline (mc_meta.*) y los DO de los .sql son PL/pgSQL
    global plpgsql_ok
    try:
        # DO (manejador inline) y función normal (validador + manejador de llamada): pueden fallar por separado
        cur.execute("DO $$ BEGIN NULL; END $$")
        cur.execute("CREATE OR REPLACE FUNCTION pg_temp.mc_prueba_plpgsql() RETURNS int "
                    "LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$")
        cur.execute("SELECT pg_temp.mc_prueba_plpgsql()")
    except Exception as e:  # noqa: BLE001
        plpgsql_ok = False
        linea(MAL, f"{PLPGSQL_MAL}: {str(e).strip().splitlines()[0]}")
        print("           → Las teselas se sirven igual, pero NO se pueden cargar capas (el pipeline usa PL/pgSQL).")
        print("             Lo tiene que arreglar sistemas en el servidor de BD; datos para ellos:")
        for etiqueta, sql in (
            ("probin de plpgsql (handler, inline, validator)",
             """SELECT string_agg(p.proname || '=' || coalesce(p.probin, '?'), ', ')
                  FROM pg_language l JOIN pg_proc p ON p.oid IN (l.lanplcallfoid, l.laninline, l.lanvalidator)
                 WHERE l.lanname = 'plpgsql'"""),
            ("dynamic_library_path", "SELECT current_setting('dynamic_library_path')"),
            ("extensión plpgsql", "SELECT extversion FROM pg_extension WHERE extname = 'plpgsql'"),
        ):
            val, err2 = probar(sql)
            print(f"             {etiqueta:<46} {val if err2 is None else 'error: ' + err2}")
    else:
        linea(OK, "PL/pgSQL (funciones del pipeline): OK")
    # Fuerza un worker paralelo: si el servidor no puede arrancarlos, fallan consultas grandes y VACUUM
    global paralelo_ok
    try:
        try:
            cur.execute("SET debug_parallel_query = on")      # PostgreSQL 16+
        except Exception:  # noqa: BLE001
            cur.execute("SET force_parallel_mode = on")        # PostgreSQL <= 15
        cur.execute("SELECT count(*) FROM pg_class")
        cur.fetchall()
        linea(OK, "Workers paralelos: OK")
    except Exception as e:  # noqa: BLE001
        paralelo_ok = False
        linea(AVISO, f"Workers paralelos fallan: {str(e).strip().splitlines()[0]}")
        print("           → Teselas: tilekiln_servicio.sh ya los desactiva (max_parallel_workers_per_gather=0).")
        print("             --arreglar usa VACUUM sin paralelismo. Lo tiene que arreglar sistemas en el servidor.")
    finally:
        for g in ("debug_parallel_query", "force_parallel_mode"):
            try:
                cur.execute(f"RESET {g}")
            except Exception:  # noqa: BLE001
                pass
    for ext, ver, esq in q(cur, """SELECT e.extname, e.extversion, n.nspname FROM pg_extension e
                                   JOIN pg_namespace n ON n.oid = e.extnamespace
                                  WHERE e.extname LIKE 'postgis%' ORDER BY 1"""):
        print(f"           extensión {ext} {ver} en esquema {esq}")

    print("\n== Permisos de", usuario)
    crear, temp = q(cur, "SELECT has_database_privilege(current_database(), 'CREATE'), "
                         "has_database_privilege(current_database(), 'TEMP')")[0]
    linea(OK if crear else AVISO, f"CREATE en la BD: {'sí' if crear else 'no'} "
          "(solo hace falta para crear esquemas nuevos y la caché de Tilekiln)")
    linea(OK if temp else MAL, f"Tablas temporales: {'sí' if temp else 'no'}")
    esquemas = q(cur, """SELECT n.nspname, n.nspowner::regrole::text, pg_has_role(current_user, n.nspowner, 'USAGE')
                           FROM pg_namespace n WHERE n.nspname LIKE 'mc\\_%' ORDER BY 1""")
    if not esquemas:
        linea(AVISO, "No hay esquemas mc_* (se crearán en la primera ejecución del pipeline)")
    for esq, dueno, es_mio in esquemas:
        linea(OK if es_mio else MAL, f"{esq:<22} propietario {dueno}"
              + ("" if es_mio else f" → {usuario} no es ese usuario ni miembro de su rol"))
    for dueno, n in q(cur, """SELECT c.relowner::regrole::text, count(*) FROM pg_class c
                                JOIN pg_namespace n ON n.oid = c.relnamespace
                               WHERE n.nspname LIKE 'mc\\_%' AND c.relkind IN ('r','p','v')
                                 AND NOT pg_has_role(current_user, c.relowner, 'USAGE')
                               GROUP BY 1"""):
        linea(MAL, f"{n} tablas/vistas mc_* de {dueno}, sin acceso como propietario")
    esq_postgis = {e for (e,) in q(cur, """SELECT n.nspname FROM pg_extension x JOIN pg_namespace n
                                             ON n.oid = x.extnamespace WHERE x.extname = 'postgis'""")}
    for esq in ("public", "public_modelo_2025"):
        r = q(cur, "SELECT has_schema_privilege(%s, 'USAGE') FROM pg_namespace WHERE nspname = %s", (esq, esq))
        if r:
            critico = esq in esq_postgis
            linea(OK if r[0][0] else (MAL if critico else AVISO),
                  f"USAGE en {esq}: {'sí' if r[0][0] else 'no'}"
                  + ("" if r[0][0] or critico else " (no importa: PostGIS no está en este esquema)"))

    print("\n== Estado del pipeline")
    viejas = q(cur, """SELECT count(*) FILTER (WHERE p.prosrc ~* '_st_(intersects|covers)'), count(*)
                         FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'mc_meta'""")[0]
    if viejas[1] == 0:
        linea(AVISO, "Sin funciones mc_meta (se aplican al lanzar el pipeline o con --arreglar)")
    else:
        linea(OK if viejas[0] == 0 else AVISO,
              f"Funciones mc_meta: {viejas[1]}" + (f", {viejas[0]} de la versión PostGIS 2.5 → --arreglar"
                                                    if viejas[0] else " (versión PostGIS 3)"))
    ajenas = q(cur, """SELECT p.proowner::regrole::text, count(*),
                              pg_has_role(current_user, n.nspowner, 'USAGE')
                         FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
                        WHERE n.nspname = 'mc_meta' AND NOT pg_has_role(current_user, p.proowner, 'USAGE')
                        GROUP BY 1, 3""")
    for dueno, n, dueno_esquema in ajenas:
        # El dueño del esquema puede borrarlas: --arreglar las borra y recrea en una transacción
        linea(AVISO if dueno_esquema else MAL,
              f"{n} funciones mc_meta son de {dueno} (no se pueden reemplazar con CREATE OR REPLACE)"
              + (" → --arreglar las recrea" if dueno_esquema
                 else f" → DBA: ALTER FUNCTION ... OWNER TO {usuario}"))
    staging = q(cur, """SELECT count(*), coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c
                          JOIN pg_namespace n ON n.oid = c.relnamespace
                         WHERE n.nspname = 'mc_staging' AND c.relkind = 'r'""")[0]
    if staging[0]:
        linea(AVISO, f"{staging[0]} tablas sobrantes en mc_staging ({staging[1] / 1e6:,.0f} MB) → --arreglar")
    sin_stats = q(cur, """SELECT count(*) FROM pg_stat_user_tables s
                           WHERE s.schemaname LIKE 'mc\\_servicio\\_%' AND pg_relation_size(s.relid) > 0
                             AND s.last_analyze IS NULL AND s.last_autoanalyze IS NULL""")[0][0]
    linea(OK if not sin_stats else AVISO,
          f"Tablas de servicio sin estadísticas: {sin_stats}" + (" → --arreglar" if sin_stats else ""))
    tam = q(cur, "SELECT pg_size_pretty(pg_database_size(current_database()))")[0][0]
    print(f"           tamaño de la BD: {tam} (detalle por capa: inventario_capas.py)")

    print("\n== Configuración del servidor")
    for nombre, valor in q(cur, """SELECT name, setting || coalesce(' ' || unit, '') FROM pg_settings
                                    WHERE name IN ('shared_buffers','effective_cache_size','work_mem',
                                    'maintenance_work_mem','random_page_cost','jit','max_connections',
                                    'io_method','effective_io_concurrency','max_parallel_workers_per_gather')
                                    ORDER BY 1"""):
        print(f"           {nombre:<32} {valor}")
    print(f"           search_path (sesión)             {q(cur, 'SHOW search_path')[0][0]}")
    conn.close()

    print("\n== Clientes en esta máquina")
    import psycopg2
    v2 = psycopg2.__libpq_version__
    linea(OK if v2 >= 100000 else MAL, f"psycopg2 (pipeline) libpq {v2 // 10000}")
    try:
        import psycopg
        v3 = psycopg.pq.version()
        linea(OK if v3 >= 100000 else MAL, f"psycopg (Tilekiln) libpq {v3 // 10000} [{psycopg.pq.__impl__}]"
              + ("" if v3 >= 100000 else " → .venv/bin/pip install 'psycopg[binary]'"))
    except ImportError:
        linea(AVISO, "psycopg (Tilekiln) no instalado en este Python")
    probar_ogr(db)
    psql = shutil.which("psql")
    if psql:
        r = subprocess.run([psql, "-X", "-qAt", "-d", db, "-c", "select 1"], capture_output=True, text=True)
        linea(OK if r.returncode == 0 else AVISO, f"psql {psql}: "
              + ("conecta" if r.returncode == 0 else f"no conecta ({r.stderr.strip()[:80]}). "
                 "No es imprescindible: el pipeline y estas herramientas no lo usan"))


def probar_ogr(db: str) -> None:
    """ogr2ogr carga los FGB: debe poder autenticarse (SCRAM necesita libpq >= 10)."""
    if not shutil.which("ogr2ogr"):
        linea(MAL, "ogr2ogr no está en el PATH (necesario para cargar FGB)")
        return
    ver = subprocess.run(["ogr2ogr", "--version"], capture_output=True, text=True).stdout.strip()
    r = subprocess.run(["ogrinfo", "-ro", "-q", f"PG:dbname={db}", "-sql", "SELECT 1 AS ok"],
                       capture_output=True, text=True, env=os.environ.copy())
    if r.returncode == 0:
        linea(OK, f"ogr2ogr conecta con la BD ({ver})")
    else:
        linea(MAL, f"ogr2ogr NO conecta ({ver}): {r.stderr.strip().splitlines()[-1][:120] if r.stderr.strip() else 'error'}"
              " → instalar GDAL moderno (ver COMANDOS_PG18.txt, sección 0b)")


def arreglar(db: str) -> None:
    print("\n== Puesta a punto")
    if plpgsql_ok:
        rp.psql_file(db, rp.SQL_DIR / "00_schemas.sql")
        print("  aplicado 00_schemas.sql")
        f = rp.fichero_funciones(db)
        recreadas = rp.aplicar_funciones(db, f)
        print(f"  aplicado {f.relative_to(rp.SQL_DIR)}"
              + (f" (recreadas {len(recreadas)} funciones que eran de otro propietario)" if recreadas else ""))
    else:
        print("  OMITIDO 00_schemas + 01_funciones (necesitan PL/pgSQL); se hace el resto")
    conn = rp.connect(db)
    cur = conn.cursor()
    for (t,) in q(cur, "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE n.nspname = 'mc_staging' AND c.relkind = 'r'"):
        cur.execute(f'DROP TABLE IF EXISTS mc_staging."{t}"')
        print(f"  borrado mc_staging.{t}")
    for esq, tabla in q(cur, """SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                                 WHERE n.nspname LIKE 'mc\\_servicio\\_%' AND c.relkind = 'r'
                                   AND NOT EXISTS (SELECT 1 FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid
                                                   JOIN pg_am am ON am.oid = ic.relam
                                                   WHERE i.indrelid = c.oid AND am.amname = 'gist')"""):
        idx = ("sidx_" + esq.replace("mc_servicio_", "svc_") + "_" + tabla)[:63]
        cur.execute(f'CREATE INDEX IF NOT EXISTS "{idx}" ON "{esq}"."{tabla}" USING gist (the_geom)')
        print(f"  GiST creado en {esq}.{tabla}")
    tablas = q(cur, """SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname LIKE 'mc\\_%' AND n.nspname <> 'mc_staging'
                          AND c.relkind = 'r' AND pg_relation_size(c.oid) > 0
                        ORDER BY pg_relation_size(c.oid)""")
    t0 = time.monotonic()
    fallos = 0
    for i, (esq, tabla) in enumerate(tablas, 1):
        try:
            cur.execute(f'VACUUM (ANALYZE{"" if paralelo_ok else ", PARALLEL 0"}) "{esq}"."{tabla}"')
        except Exception as e:  # noqa: BLE001
            fallos += 1
            print(f"  ERROR en VACUUM {esq}.{tabla}: {str(e).splitlines()[0]}")
        if i % 25 == 0 or i == len(tablas):
            print(f"  VACUUM ANALYZE {i}/{len(tablas)} ({time.monotonic() - t0:,.0f} s)")
    for (t,) in q(cur, "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                       "WHERE n.nspname = 'mc_productores' AND c.relkind = 'p'"):
        cur.execute(f'ANALYZE mc_productores."{t}"')
    conn.close()
    print(f"  hecho ({fallos} tablas con error)" if fallos else "  hecho")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.environ.get("PGDATABASE", "mapabasexyz"))
    ap.add_argument("--arreglar", action="store_true", help="pone a punto la BD tras la migración")
    args = ap.parse_args()
    informe(args.db)
    if args.arreglar:
        # Sin PL/pgSQL aún se puede limpiar, indexar y analizar; con otros [MAL], no
        if [p for p in problemas if not p.startswith(PLPGSQL_MAL)]:
            print("\nNo se arregla nada: antes hay que resolver los [MAL] de arriba.")
            sys.exit(1)
        arreglar(args.db)
    print("\nResultado:", "TODO OK" if not problemas else f"{len(problemas)} problemas:")
    for p in problemas:
        print("  -", p)
    sys.exit(1 if problemas else 0)


if __name__ == "__main__":
    main()
