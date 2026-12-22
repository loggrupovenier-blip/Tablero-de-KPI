import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime

# ── Detectar si usar PostgreSQL o SQLite ─────────────────────────────────────
DATABASE_URL = os.environ.get('DATABASE_URL', '')

if DATABASE_URL:
    import psycopg2
    import psycopg2.extras
    import psycopg2.pool
    USE_PG = True
else:
    USE_PG = False
    DB_NAME = 'kpi.db'

# OJO con los nombres: la columna "unidad" guarda el TIPO DE DATO (#, 0.00, %, $, HH:MM:SS), que define formato
# y cálculos. La "Unidad" que se escribe a mano y se ve en el tablero está en "unidad_medida".
_COLS_ELEM = ("id, codigo, descripcion, duenio, unidad, calculo, polaridad, definicion, objetivo, "
              "forma_calculo, excluye, periodicidad, fuente_info, tipo, orden, es_critico, "
              "formula, formula_obj, formula_gatillo, unidad_medida")
_COLS_INSERT_ELEM = ("codigo, descripcion, duenio, unidad, calculo, polaridad, definicion, objetivo, "
                     "forma_calculo, excluye, periodicidad, fuente_info, tipo, orden, es_critico, "
                     "formula, formula_obj, formula_gatillo, unidad_medida")
_TIPO_IDX = {'obj': 0, 'real': 1, 'gatillo': 2}


# ── Conexiones ───────────────────────────────────────────────────────────────
# En PostgreSQL se reutilizan conexiones (pool). Abrir una conexión nueva en
# cada consulta (con SSL) era la principal causa de lentitud en Render.

_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    1, int(os.environ.get('DB_POOL_MAX', '10')), DATABASE_URL,
                    keepalives=1, keepalives_idle=30,
                    keepalives_interval=10, keepalives_count=5)
    return _pool


def _checkout_pg():
    """Obtiene una conexión del pool verificando que siga viva."""
    pool = _get_pool()
    ultimo_error = None
    for _ in range(3):
        conn = pool.getconn()
        try:
            if conn.closed:
                raise psycopg2.OperationalError('conexión cerrada')
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute('SELECT 1')
            cur.close()
            conn.autocommit = False
            return conn
        except psycopg2.Error as e:
            ultimo_error = e
            try:
                pool.putconn(conn, close=True)
            except Exception:
                pass
    raise ultimo_error


@contextmanager
def conexion():
    """Entrega una conexión; hace commit al salir y rollback si hay error."""
    if USE_PG:
        conn = _checkout_pg()
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            _get_pool().putconn(conn)
    else:
        conn = sqlite3.connect(DB_NAME, timeout=30)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def ph(n=1):
    """Placeholder: %s para postgres, ? para sqlite."""
    if USE_PG:
        return ', '.join(['%s'] * n)
    return ', '.join(['?'] * n)


def P():
    """Placeholder único."""
    return '%s' if USE_PG else '?'


def adapt_query(q):
    """Convierte ? a %s si estamos en postgres."""
    if USE_PG:
        return q.replace('?', '%s')
    return q


# ── Inicialización ───────────────────────────────────────────────────────────

def _preparar_valores(c):
    """Índice único (kpi_id, fecha, tipo): permite UPSERT y acelera las lecturas.
    Se ejecuta una sola vez: normaliza fechas con hora y elimina duplicados previos."""
    if USE_PG:
        c.execute("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                  "AND indexname = 'ux_valores_kpi_fecha_tipo'")
    else:
        c.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_valores_kpi_fecha_tipo'")
    if c.fetchone():
        return
    c.execute("UPDATE valores SET fecha = SUBSTR(fecha, 1, 10) "
              "WHERE LENGTH(fecha) > 10 AND fecha LIKE '____-__-__%'")
    if USE_PG:
        c.execute('''DELETE FROM valores a USING valores b
                     WHERE a.id < b.id AND a.kpi_id = b.kpi_id
                       AND a.fecha = b.fecha AND a.tipo = b.tipo''')
    else:
        c.execute('''DELETE FROM valores WHERE id NOT IN
                     (SELECT MAX(id) FROM valores GROUP BY kpi_id, fecha, tipo)''')
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_valores_kpi_fecha_tipo ON valores (kpi_id, fecha, tipo)")


def _migrar_acciones(c):
    """Agrega a 'acciones' las columnas que vinculan el plan con la celda del tablero (kpi, fecha, tipo)."""
    nuevas = [('kpi_id', 'INTEGER'), ('kpi_fecha', 'TEXT'), ('kpi_tipo', 'TEXT'), ('fecha_fin', 'TEXT')]
    if USE_PG:
        for nombre, tipo in nuevas:
            c.execute(f"ALTER TABLE acciones ADD COLUMN IF NOT EXISTS {nombre} {tipo}")
    else:
        c.execute("PRAGMA table_info(acciones)")
        existentes = {r[1] for r in c.fetchall()}
        for nombre, tipo in nuevas:
            if nombre not in existentes:
                c.execute(f"ALTER TABLE acciones ADD COLUMN {nombre} {tipo}")
    c.execute("CREATE INDEX IF NOT EXISTS ix_acciones_celda ON acciones (kpi_id, kpi_fecha, kpi_tipo)")


def _migrar_formulas(c):
    """Columnas de los KPI calculados por fórmula: una fórmula por fila del tablero.
    formula = fórmula de la fila Real, formula_obj = Objetivo, formula_gatillo = Gatillo.
    (formula_tipos es de la versión anterior: solo se usa para migrar.)"""
    if USE_PG:
        c.execute("SELECT column_name FROM information_schema.columns "
                  "WHERE table_schema = current_schema() AND table_name = 'maestro_kpi'")
        existentes = {r[0] for r in c.fetchall()}
    else:
        c.execute("PRAGMA table_info(maestro_kpi)")
        existentes = {r[1] for r in c.fetchall()}
    for nombre in ('formula', 'formula_tipos', 'formula_obj', 'formula_gatillo'):
        if nombre not in existentes:
            c.execute(f"ALTER TABLE maestro_kpi ADD COLUMN {nombre} TEXT")
    # Migración única: la versión anterior aplicaba la misma fórmula a varias filas según formula_tipos
    if 'formula_obj' not in existentes:
        c.execute("UPDATE maestro_kpi SET formula_obj = formula "
                  "WHERE formula IS NOT NULL AND formula <> '' AND formula_tipos LIKE '%obj%'")
        c.execute("UPDATE maestro_kpi SET formula_gatillo = formula "
                  "WHERE formula IS NOT NULL AND formula <> '' AND formula_tipos LIKE '%gatillo%'")


def _migrar_unidad_medida(c):
    """Agrega la columna de la Unidad escrita a mano (la columna 'unidad' es el Tipo de Dato)."""
    if USE_PG:
        c.execute("ALTER TABLE maestro_kpi ADD COLUMN IF NOT EXISTS unidad_medida TEXT")
    else:
        c.execute("PRAGMA table_info(maestro_kpi)")
        if 'unidad_medida' not in {r[1] for r in c.fetchall()}:
            c.execute("ALTER TABLE maestro_kpi ADD COLUMN unidad_medida TEXT")
    # Por defecto la Unidad es igual al Tipo de Dato (no toca las que ya se escribieron)
    c.execute("UPDATE maestro_kpi SET unidad_medida = unidad "
              "WHERE (unidad_medida IS NULL OR unidad_medida = '') AND unidad <> ''")


def init_db():
    with conexion() as conn:
        c = conn.cursor()

        if USE_PG:
            # Evita choques si varios workers arrancan a la vez
            c.execute("SELECT pg_advisory_xact_lock(827364)")

            c.execute('''CREATE TABLE IF NOT EXISTS maestro_kpi (
                id SERIAL PRIMARY KEY,
                codigo TEXT,
                descripcion TEXT,
                duenio TEXT,
                unidad TEXT,
                calculo TEXT,
                polaridad TEXT,
                definicion TEXT,
                objetivo TEXT,
                forma_calculo TEXT,
                excluye TEXT,
                periodicidad TEXT,
                fuente_info TEXT,
                tipo TEXT DEFAULT 'kpi',
                orden INTEGER DEFAULT 0,
                es_critico TEXT DEFAULT 'no'
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS valores (
                id SERIAL PRIMARY KEY,
                kpi_id INTEGER,
                fecha TEXT,
                tipo TEXT,
                valor DOUBLE PRECISION,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            # Tablas creadas antes con REAL (4 bytes) perdían precisión en valores grandes
            c.execute("SELECT data_type FROM information_schema.columns "
                      "WHERE table_schema = current_schema() AND table_name='valores' AND column_name='valor'")
            col = c.fetchone()
            if col and col[0] == 'real':
                c.execute("ALTER TABLE valores ALTER COLUMN valor TYPE DOUBLE PRECISION")

            c.execute('''CREATE TABLE IF NOT EXISTS kpi_periodos_activos (
                id SERIAL PRIMARY KEY,
                kpi_id INTEGER,
                fecha_inicio TEXT,
                fecha_fin TEXT,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS comentarios (
                id SERIAL PRIMARY KEY,
                kpi_id INTEGER,
                fecha TEXT,
                tipo TEXT,
                comentario TEXT,
                plan_accion TEXT,
                fecha_creacion TEXT,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS acciones (
                id SERIAL PRIMARY KEY,
                fecha TEXT,
                accion TEXT,
                descripcion TEXT,
                reunion TEXT,
                tema TEXT,
                pilar_dpo TEXT,
                responsable TEXT,
                estado TEXT,
                prioridad TEXT,
                fecha_creacion TEXT,
                fecha_modificacion TEXT
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS opciones_menu (
                id SERIAL PRIMARY KEY,
                categoria TEXT,
                valor TEXT,
                UNIQUE(categoria, valor)
            )''')

            c.execute("SELECT COUNT(*) FROM maestro_kpi WHERE tipo='kpi'")
            if c.fetchone()[0] == 0:
                c.execute('''INSERT INTO maestro_kpi
                    (codigo, descripcion, duenio, unidad, calculo, polaridad, tipo, orden,
                     definicion, objetivo, forma_calculo, excluye, periodicidad, fuente_info, es_critico)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                    ('1.1', 'Lesiones con tarea modificada', 'Ref Seguridad', '#', 'suma', '▼', 'kpi', 0,
                     'Número de lesiones que modifican tarea', 'Reducir a 0', 'Suma de eventos',
                     'Ninguna', 'diaria', 'Registro interno', 'no'))

        else:
            c.execute('''CREATE TABLE IF NOT EXISTS maestro_kpi (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo TEXT,
                descripcion TEXT,
                duenio TEXT,
                unidad TEXT,
                calculo TEXT,
                polaridad TEXT,
                definicion TEXT,
                objetivo TEXT,
                forma_calculo TEXT,
                excluye TEXT,
                periodicidad TEXT,
                fuente_info TEXT,
                tipo TEXT DEFAULT 'kpi',
                orden INTEGER DEFAULT 0,
                es_critico TEXT DEFAULT 'no'
            )''')

            c.execute("PRAGMA table_info(maestro_kpi)")
            columnas = [col[1] for col in c.fetchall()]
            for col, defval in [('tipo', "'kpi'"), ('orden', '0'), ('es_critico', "'no'")]:
                if col not in columnas:
                    c.execute(f"ALTER TABLE maestro_kpi ADD COLUMN {col} TEXT DEFAULT {defval}")

            c.execute('''CREATE TABLE IF NOT EXISTS valores (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kpi_id INTEGER,
                fecha TEXT,
                tipo TEXT,
                valor REAL,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS kpi_periodos_activos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kpi_id INTEGER,
                fecha_inicio TEXT,
                fecha_fin TEXT,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS comentarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kpi_id INTEGER,
                fecha TEXT,
                tipo TEXT,
                comentario TEXT,
                plan_accion TEXT,
                fecha_creacion TEXT,
                FOREIGN KEY(kpi_id) REFERENCES maestro_kpi(id)
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS acciones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fecha TEXT,
                accion TEXT,
                descripcion TEXT,
                reunion TEXT,
                tema TEXT,
                pilar_dpo TEXT,
                responsable TEXT,
                estado TEXT,
                prioridad TEXT,
                fecha_creacion TEXT,
                fecha_modificacion TEXT
            )''')

            c.execute('''CREATE TABLE IF NOT EXISTS opciones_menu (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                categoria TEXT,
                valor TEXT,
                UNIQUE(categoria, valor)
            )''')

            # Insertar opciones de menú por defecto
            c.execute("SELECT COUNT(*) FROM opciones_menu")
            if c.fetchone()[0] == 0:
                opciones_default = [
                    ('reunion', 'Diaria'),
                    ('reunion', 'Semanal'),
                    ('reunion', 'Mensual'),
                    ('reunion', 'Extraordinaria'),
                    ('tema', 'Seguridad'),
                    ('tema', 'Producción'),
                    ('tema', 'Calidad'),
                    ('tema', 'Mantenimiento'),
                    ('tema', 'Logística'),
                    ('tema', 'Recursos Humanos'),
                    ('pilar_dpo', 'Pilar 1 - Seguridad'),
                    ('pilar_dpo', 'Pilar 2 - Confiabilidad'),
                    ('pilar_dpo', 'Pilar 3 - Costos'),
                    ('pilar_dpo', 'Pilar 4 - Personas'),
                    ('responsable', 'Juan Pérez'),
                    ('responsable', 'María González'),
                    ('responsable', 'Carlos Rodríguez'),
                    ('responsable', 'Ana Martínez'),
                    ('estado', 'Pendiente'),
                    ('estado', 'En progreso'),
                    ('estado', 'Completado'),
                    ('estado', 'Cancelado'),
                    ('estado', 'Bloqueado'),
                    ('prioridad', 'Alta'),
                    ('prioridad', 'Media'),
                    ('prioridad', 'Baja'),
                    ('prioridad', 'Crítica')
                ]
                for cat, val in opciones_default:
                    c.execute("INSERT INTO opciones_menu (categoria, valor) VALUES (?, ?)", (cat, val))

            c.execute("SELECT COUNT(*) FROM maestro_kpi WHERE tipo='kpi'")
            if c.fetchone()[0] == 0:
                c.execute('''INSERT INTO maestro_kpi
                    (codigo, descripcion, duenio, unidad, calculo, polaridad, tipo, orden,
                     definicion, objetivo, forma_calculo, excluye, periodicidad, fuente_info, es_critico)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    ('1.1', 'Lesiones con tarea modificada', 'Ref Seguridad', '#', 'suma', '▼', 'kpi', 0,
                     'Número de lesiones que modifican tarea', 'Reducir a 0', 'Suma de eventos',
                     'Ninguna', 'diaria', 'Registro interno', 'no'))

        # Migración: vínculo de las acciones con la celda del tablero
        _migrar_acciones(c)

        # Migración: KPI calculados por fórmula
        _migrar_formulas(c)

        # Migración: Unidad escrita (visible en el tablero)
        _migrar_unidad_medida(c)

        # Configuración compartida entre dispositivos (ej.: fecha del último accidente)
        c.execute("CREATE TABLE IF NOT EXISTS configuracion (clave TEXT PRIMARY KEY, valor TEXT)")

        # Feriados (se ocultan del tablero)
        c.execute("CREATE TABLE IF NOT EXISTS feriados (fecha TEXT PRIMARY KEY, descripcion TEXT)")

        # Índices (ambos motores)
        _preparar_valores(c)
        c.execute("CREATE INDEX IF NOT EXISTS ix_periodos_kpi ON kpi_periodos_activos (kpi_id)")
        c.execute("CREATE INDEX IF NOT EXISTS ix_comentarios_kpi ON comentarios (kpi_id, fecha, tipo)")


# ── MAESTRO ──────────────────────────────────────────────────────────────────

def _row_to_elem(row):
    return {
        'id': row[0],
        'codigo': row[1] or '',
        'descripcion': row[2] or '',
        'duenio': row[3] or '',
        'unidad': row[4] or '',
        'calculo': row[5] or '',
        'polaridad': row[6] or '',
        'definicion': row[7] or '',
        'objetivo': row[8] or '',
        'forma_calculo': row[9] or '',
        'excluye': row[10] or '',
        'periodicidad': row[11] or '',
        'fuente_info': row[12] or '',
        'tipo': row[13] or 'kpi',
        'orden': row[14] or 0,
        'es_critico': row[15] or 'no',
        'formula_real': row[16] or '',
        'formula_obj': row[17] or '',
        'formula_gatillo': row[18] or '',
        'unidad_medida': row[19] or ''
    }


def get_elementos_ordenados():
    with conexion() as conn:
        c = conn.cursor()
        c.execute(f"SELECT {_COLS_ELEM} FROM maestro_kpi ORDER BY orden, id")
        rows = c.fetchall()
    return [_row_to_elem(r) for r in rows]


def _agrupar_valores(rows):
    """rows: (kpi_id, fecha, tipo, valor) -> {kpi_id: (obj, real, gatillo)}"""
    res = {}
    for kpi_id, fecha, tipo, valor in rows:
        idx = _TIPO_IDX.get(tipo)
        if idx is None:
            continue
        d = res.get(kpi_id)
        if d is None:
            d = res[kpi_id] = ({}, {}, {})
        d[idx][fecha] = valor
    return res


def get_valores_anio(year):
    """Todos los valores del año, de todos los KPIs, en UNA sola consulta."""
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT kpi_id, fecha, tipo, valor FROM valores WHERE fecha BETWEEN ? AND ?"),
            (f"{year}-01-01", f"{year}-12-31"))
        rows = c.fetchall()
    return _agrupar_valores(rows)


def get_todos_valores():
    """Todos los valores de todos los KPIs (para exportar), en UNA sola consulta."""
    with conexion() as conn:
        c = conn.cursor()
        c.execute("SELECT kpi_id, fecha, tipo, valor FROM valores")
        rows = c.fetchall()
    return _agrupar_valores(rows)


def get_valores(kpi_id, year):
    return get_valores_anio_kpi(kpi_id, f"{year}-01-01", f"{year}-12-31")


def get_valores_anio_kpi(kpi_id, start, end):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT fecha, tipo, valor FROM valores WHERE kpi_id=? AND fecha BETWEEN ? AND ?"),
            (kpi_id, start, end))
        rows = c.fetchall()
    obj, real, gatillo = {}, {}, {}
    destinos = {'obj': obj, 'real': real, 'gatillo': gatillo}
    for fecha, tipo, valor in rows:
        if tipo in destinos:
            destinos[tipo][fecha] = valor
    return obj, real, gatillo


def get_valores_completos(kpi_id):
    """Obtiene todos los valores de un KPI sin filtrar por año"""
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT fecha, tipo, valor FROM valores WHERE kpi_id=?"),
            (kpi_id,))
        rows = c.fetchall()
    obj, real, gatillo = {}, {}, {}
    destinos = {'obj': obj, 'real': real, 'gatillo': gatillo}
    for fecha, tipo, valor in rows:
        if tipo in destinos:
            destinos[tipo][fecha] = valor
    return obj, real, gatillo


_SQL_UPSERT_VALOR = ("INSERT INTO valores (kpi_id, fecha, tipo, valor) VALUES (?,?,?,?) "
                     "ON CONFLICT (kpi_id, fecha, tipo) DO UPDATE SET valor = excluded.valor")


def set_valor(kpi_id, fecha, tipo, valor):
    with conexion() as conn:
        c = conn.cursor()
        if valor is not None and valor != '':
            c.execute(adapt_query(_SQL_UPSERT_VALOR), (kpi_id, fecha, tipo, float(valor)))
        else:
            c.execute(adapt_query("DELETE FROM valores WHERE kpi_id=? AND fecha=? AND tipo=?"),
                      (kpi_id, fecha, tipo))


def upsert_valores_masivo(registros):
    """
    Guarda muchos valores en una sola transacción.
    registros: iterable de tuplas (kpi_id, fecha, tipo, valor). Si hay repetidos, gana el último.
    """
    unicos = {}
    for kpi_id, fecha, tipo, valor in registros:
        if valor is None or valor == '':
            continue
        unicos[(kpi_id, fecha, tipo)] = float(valor)
    filas = [(k[0], k[1], k[2], v) for k, v in unicos.items()]
    if not filas:
        return 0
    with conexion() as conn:
        c = conn.cursor()
        sufijo = " ON CONFLICT (kpi_id, fecha, tipo) DO UPDATE SET valor = excluded.valor"
        if USE_PG:
            psycopg2.extras.execute_values(
                c, "INSERT INTO valores (kpi_id, fecha, tipo, valor) VALUES %s" + sufijo,
                filas, page_size=1000)
        else:
            c.executemany(
                "INSERT INTO valores (kpi_id, fecha, tipo, valor) VALUES (?,?,?,?)" + sufijo, filas)
    return len(filas)


def importar_valores_masivos(kpi_id, valores_list):
    """
    Importa múltiples valores de forma masiva
    valores_list: lista de tuplas (fecha, tipo, valor)
    """
    return upsert_valores_masivo((kpi_id, fecha, tipo, valor) for fecha, tipo, valor in valores_list)


def _unidad_medida(data):
    """Unidad escrita; si viene vacía, por defecto es igual al Tipo de Dato."""
    return (data.get('unidad_medida') or '').strip() or data.get('unidad') or ''


def _params_elemento(data, orden):
    return (data.get('codigo'), data.get('descripcion'), data.get('duenio'), data.get('unidad'),
            data.get('calculo'), data.get('polaridad'), data.get('definicion', ''),
            data.get('objetivo', ''), data.get('forma_calculo', ''), data.get('excluye', ''),
            data.get('periodicidad', ''), data.get('fuente_info', ''), data.get('tipo', 'kpi'),
            orden, data.get('es_critico', 'no'),
            data.get('formula_real', '') or '', data.get('formula_obj', '') or '',
            data.get('formula_gatillo', '') or '', _unidad_medida(data))


def agregar_elemento(data):
    with conexion() as conn:
        c = conn.cursor()
        if data.get('tipo', 'kpi') == 'kpi':
            c.execute(adapt_query(
                "SELECT id FROM maestro_kpi WHERE codigo=? AND tipo='kpi'"), (data['codigo'],))
            if c.fetchone():
                raise ValueError("El código ya existe")
        c.execute("SELECT MAX(orden) FROM maestro_kpi")
        max_orden = int(c.fetchone()[0] or 0)
        nuevo_orden = max_orden + 1
        sql = ("INSERT INTO maestro_kpi (" + _COLS_INSERT_ELEM + ") VALUES (" + ph(19) + ")")
        params = _params_elemento(data, nuevo_orden)
        if USE_PG:
            c.execute(sql + " RETURNING id", params)
            new_id = c.fetchone()[0]
        else:
            c.execute(sql, params)
            new_id = c.lastrowid
        _ubicar_elemento(c, new_id, data.get('ubicar_despues_de'))
    return new_id


def _ubicar_elemento(c, nuevo_id, despues_de):
    """Mueve el elemento recién creado: 'inicio' = primero; un id = justo debajo de ese elemento.
    Vacío o None = queda al final. Renumera el orden de todos para que quede prolijo."""
    if despues_de in (None, '', 'final'):
        return
    c.execute("SELECT id FROM maestro_kpi ORDER BY orden, id")
    ids = [r[0] for r in c.fetchall() if r[0] != nuevo_id]
    if despues_de == 'inicio':
        pos = 0
    else:
        try:
            ref = int(despues_de)
        except (TypeError, ValueError):
            return
        if ref not in ids:
            return
        pos = ids.index(ref) + 1
    ids.insert(pos, nuevo_id)
    c.executemany(adapt_query("UPDATE maestro_kpi SET orden = ? WHERE id = ?"),
                  [(i + 1, eid) for i, eid in enumerate(ids)])


def agregar_elementos_masivo(elementos):
    """Inserta muchos elementos ya validados en una sola transacción. Devuelve la cantidad."""
    if not elementos:
        return 0
    with conexion() as conn:
        c = conn.cursor()
        c.execute("SELECT MAX(orden) FROM maestro_kpi")
        orden = int(c.fetchone()[0] or 0)
        filas = []
        for data in elementos:
            orden += 1
            filas.append(_params_elemento(data, orden))
        if USE_PG:
            psycopg2.extras.execute_values(
                c, "INSERT INTO maestro_kpi (" + _COLS_INSERT_ELEM + ") VALUES %s", filas, page_size=500)
        else:
            c.executemany(
                "INSERT INTO maestro_kpi (" + _COLS_INSERT_ELEM + ") VALUES (" + ph(19) + ")", filas)
    return len(filas)


def actualizar_elemento(elemento_id, data):
    with conexion() as conn:
        c = conn.cursor()
        if data.get('tipo', 'kpi') == 'kpi' and 'codigo' in data:
            c.execute(adapt_query(
                "SELECT id FROM maestro_kpi WHERE codigo=? AND tipo='kpi' AND id != ?"),
                (data['codigo'], elemento_id))
            if c.fetchone():
                raise ValueError("El código ya existe")
        c.execute(adapt_query('''UPDATE maestro_kpi SET
            codigo=?, descripcion=?, duenio=?, unidad=?, calculo=?, polaridad=?,
            definicion=?, objetivo=?, forma_calculo=?, excluye=?, periodicidad=?,
            fuente_info=?, tipo=?, es_critico=?, formula=?, formula_obj=?, formula_gatillo=?,
            unidad_medida=?
            WHERE id=?'''),
            (data.get('codigo'), data.get('descripcion'), data.get('duenio'), data.get('unidad'),
             data.get('calculo'), data.get('polaridad'), data.get('definicion', ''),
             data.get('objetivo', ''), data.get('forma_calculo', ''), data.get('excluye', ''),
             data.get('periodicidad', ''), data.get('fuente_info', ''), data.get('tipo', 'kpi'),
             data.get('es_critico', 'no'), data.get('formula_real', '') or '',
             data.get('formula_obj', '') or '', data.get('formula_gatillo', '') or '',
             _unidad_medida(data), elemento_id))


def eliminar_elemento(elemento_id):
    with conexion() as conn:
        c = conn.cursor()
        # En PostgreSQL las claves foráneas se respetan: hay que borrar primero lo que depende del KPI
        c.execute(adapt_query("DELETE FROM valores WHERE kpi_id=?"), (elemento_id,))
        c.execute(adapt_query("DELETE FROM comentarios WHERE kpi_id=?"), (elemento_id,))
        c.execute(adapt_query("DELETE FROM kpi_periodos_activos WHERE kpi_id=?"), (elemento_id,))
        c.execute(adapt_query("DELETE FROM maestro_kpi WHERE id=?"), (elemento_id,))


def insertar_separador_despues_de(elemento_id, titulo="---"):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query("SELECT orden FROM maestro_kpi WHERE id=?"), (elemento_id,))
        row = c.fetchone()
        if not row:
            return
        orden_ref = row[0]
        c.execute(adapt_query("UPDATE maestro_kpi SET orden = orden + 1 WHERE orden > ?"), (orden_ref,))
        nuevo_orden = orden_ref + 1
        c.execute(adapt_query('''INSERT INTO maestro_kpi
            (codigo, descripcion, duenio, unidad, calculo, polaridad, definicion, objetivo,
             forma_calculo, excluye, periodicidad, fuente_info, tipo, orden, es_critico)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)'''),
            (None, titulo, '', '', '', '', '', '', '', '', '', '', 'separador', nuevo_orden, 'no'))


def reordenar_elementos(ordenes):
    with conexion() as conn:
        c = conn.cursor()
        c.executemany(adapt_query("UPDATE maestro_kpi SET orden = ? WHERE id = ?"),
                      [(item['orden'], item['id']) for item in ordenes])


def obtener_elemento_por_id(elemento_id):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(f"SELECT {_COLS_ELEM} FROM maestro_kpi WHERE id=?"), (elemento_id,))
        row = c.fetchone()
    if row:
        return _row_to_elem(row)
    return None


# ── PERÍODOS ACTIVOS ─────────────────────────────────────────────────────────

def get_periodos_activos(kpi_id):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT id, fecha_inicio, fecha_fin FROM kpi_periodos_activos WHERE kpi_id=? ORDER BY fecha_inicio"),
            (kpi_id,))
        rows = c.fetchall()
    return [{'id': r[0], 'fecha_inicio': r[1], 'fecha_fin': r[2]} for r in rows]


def get_todos_periodos_activos():
    """{kpi_id: [(fecha_inicio, fecha_fin), ...]} de todos los KPIs en UNA sola consulta."""
    with conexion() as conn:
        c = conn.cursor()
        c.execute("SELECT kpi_id, fecha_inicio, fecha_fin FROM kpi_periodos_activos")
        rows = c.fetchall()
    res = {}
    for kpi_id, ini, fin in rows:
        res.setdefault(kpi_id, []).append((ini, fin))
    return res


def activo_en_rango(periodos_kpi, fecha_inicio_str, fecha_fin_str):
    """Misma regla que kpi_activo_en_rango pero sobre períodos ya cargados en memoria."""
    if not periodos_kpi:
        return True
    return any(ini <= fecha_fin_str and fin >= fecha_inicio_str for ini, fin in periodos_kpi)


def agregar_periodo_activo(kpi_id, fecha_inicio, fecha_fin):
    with conexion() as conn:
        c = conn.cursor()
        sql = "INSERT INTO kpi_periodos_activos (kpi_id, fecha_inicio, fecha_fin) VALUES (" + ph(3) + ")"
        if USE_PG:
            c.execute(sql + " RETURNING id", (kpi_id, fecha_inicio, fecha_fin))
            new_id = c.fetchone()[0]
        else:
            c.execute(sql, (kpi_id, fecha_inicio, fecha_fin))
            new_id = c.lastrowid
    return new_id


def eliminar_periodo_activo(periodo_id):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query("DELETE FROM kpi_periodos_activos WHERE id=?"), (periodo_id,))


def kpi_activo_en_rango(kpi_id, fecha_inicio_str, fecha_fin_str):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT fecha_inicio, fecha_fin FROM kpi_periodos_activos WHERE kpi_id=?"), (kpi_id,))
        periodos = c.fetchall()
    return activo_en_rango(periodos, fecha_inicio_str, fecha_fin_str)


# ── COMENTARIOS ──────────────────────────────────────────────────────────────

def guardar_comentario(kpi_id, fecha, tipo, comentario, plan_accion):
    with conexion() as conn:
        c = conn.cursor()
        # Eliminar comentario existente
        c.execute(adapt_query(
            "DELETE FROM comentarios WHERE kpi_id=? AND fecha=? AND tipo=?"),
            (kpi_id, fecha, tipo))
        if comentario or plan_accion:
            c.execute(adapt_query(
                "INSERT INTO comentarios (kpi_id, fecha, tipo, comentario, plan_accion, fecha_creacion) VALUES (?,?,?,?,?,?)"),
                (kpi_id, fecha, tipo, comentario, plan_accion, datetime.now().isoformat()))


def obtener_comentario(kpi_id, fecha, tipo):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT comentario, plan_accion FROM comentarios WHERE kpi_id=? AND fecha=? AND tipo=?"),
            (kpi_id, fecha, tipo))
        row = c.fetchone()
    if row:
        return {'comentario': row[0] or '', 'plan_accion': row[1] or ''}
    return {'comentario': '', 'plan_accion': ''}


# ── ACCION LOG ──────────────────────────────────────────────────────────────

def get_acciones():
    with conexion() as conn:
        c = conn.cursor()
        c.execute("SELECT a.id, a.fecha, a.accion, a.descripcion, a.reunion, a.tema, a.pilar_dpo, a.responsable, "
                  "a.estado, a.prioridad, a.fecha_creacion, a.fecha_modificacion, "
                  "a.kpi_id, a.kpi_fecha, a.kpi_tipo, m.codigo, a.fecha_fin "
                  "FROM acciones a LEFT JOIN maestro_kpi m ON m.id = a.kpi_id "
                  "ORDER BY a.fecha DESC, a.fecha_creacion DESC")
        rows = c.fetchall()
    return [{
        'id': r[0],
        'fecha': r[1],
        'accion': r[2],
        'descripcion': r[3],
        'reunion': r[4],
        'tema': r[5],
        'pilar_dpo': r[6],
        'responsable': r[7],
        'estado': r[8],
        'prioridad': r[9],
        'fecha_creacion': r[10],
        'fecha_modificacion': r[11],
        'kpi_id': r[12],
        'kpi_fecha': r[13],
        'kpi_tipo': r[14],
        'kpi_codigo': r[15],
        'fecha_fin': r[16]
    } for r in rows]


def get_acciones_por_celda(kpi_id, fecha, tipo):
    """Planes de acción creados desde una celda concreta del tablero (kpi, fecha, tipo)."""
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT id, accion, estado, prioridad, responsable, fecha FROM acciones "
            "WHERE kpi_id=? AND kpi_fecha=? AND kpi_tipo=? ORDER BY fecha_creacion DESC"),
            (kpi_id, fecha, tipo))
        rows = c.fetchall()
    return [{
        'id': r[0], 'accion': r[1] or '', 'estado': r[2] or '',
        'prioridad': r[3] or '', 'responsable': r[4] or '', 'fecha': r[5] or ''
    } for r in rows]


def crear_accion(data):
    ahora = datetime.now().isoformat()
    with conexion() as conn:
        c = conn.cursor()
        sql = '''INSERT INTO acciones
            (fecha, accion, descripcion, reunion, tema, pilar_dpo, responsable, estado, prioridad, fecha_creacion, fecha_modificacion,
             kpi_id, kpi_fecha, kpi_tipo, fecha_fin)
            VALUES (''' + ph(15) + ')'
        params = (data['fecha'], data['accion'], data['descripcion'], data['reunion'],
                  data['tema'], data['pilar_dpo'], data['responsable'], data['estado'],
                  data['prioridad'], ahora, ahora,
                  (int(data['kpi_id']) if data.get('kpi_id') not in (None, '') else None),
                  data.get('kpi_fecha') or None, data.get('kpi_tipo') or None,
                  data.get('fecha_fin') or None)
        if USE_PG:
            c.execute(sql + " RETURNING id", params)
            new_id = c.fetchone()[0]
        else:
            c.execute(sql, params)
            new_id = c.lastrowid
    return new_id


def actualizar_accion(accion_id, data):
    ahora = datetime.now().isoformat()
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query('''UPDATE acciones SET
            fecha=?, accion=?, descripcion=?, reunion=?, tema=?, pilar_dpo=?,
            responsable=?, estado=?, prioridad=?, fecha_fin=?, fecha_modificacion=?
            WHERE id=?'''),
            (data['fecha'], data['accion'], data['descripcion'], data['reunion'],
             data['tema'], data['pilar_dpo'], data['responsable'], data['estado'],
             data['prioridad'], data.get('fecha_fin') or None, ahora, accion_id))


def eliminar_accion(accion_id):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query("DELETE FROM acciones WHERE id=?"), (accion_id,))


# ── OPCIONES PARA MENÚS DESPLEGABLES ────────────────────────────────────────

def get_opciones_menu():
    with conexion() as conn:
        c = conn.cursor()
        c.execute("SELECT categoria, valor FROM opciones_menu ORDER BY categoria, valor")
        rows = c.fetchall()
    opciones = {}
    for cat, val in rows:
        opciones.setdefault(cat, []).append(val)
    return opciones


def agregar_opcion_menu(categoria, valor):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT id FROM opciones_menu WHERE categoria=? AND valor=?"),
            (categoria, valor))
        if c.fetchone():
            return
        c.execute(adapt_query(
            "INSERT INTO opciones_menu (categoria, valor) VALUES (?,?)"),
            (categoria, valor))


def eliminar_opcion_menu(categoria, valor):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "DELETE FROM opciones_menu WHERE categoria=? AND valor=?"),
            (categoria, valor))


def get_config(clave):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query("SELECT valor FROM configuracion WHERE clave=?"), (clave,))
        row = c.fetchone()
    return row[0] if row else None


def set_config(clave, valor):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "INSERT INTO configuracion (clave, valor) VALUES (?,?) "
            "ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor"),
            (clave, valor))


# ── FERIADOS ─────────────────────────────────────────────────────────────────

def get_feriados(year=None):
    with conexion() as conn:
        c = conn.cursor()
        if year:
            c.execute(adapt_query(
                "SELECT fecha, descripcion FROM feriados WHERE fecha >= ? AND fecha <= ? ORDER BY fecha"),
                (f"{year}-01-01", f"{year}-12-31"))
        else:
            c.execute("SELECT fecha, descripcion FROM feriados ORDER BY fecha")
        rows = c.fetchall()
    return [{'fecha': r[0], 'descripcion': r[1] or ''} for r in rows]


def get_feriados_set(year):
    return {f['fecha'] for f in get_feriados(year)}


def agregar_feriado(fecha, descripcion):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "INSERT INTO feriados (fecha, descripcion) VALUES (?,?) "
            "ON CONFLICT (fecha) DO UPDATE SET descripcion = EXCLUDED.descripcion"),
            (fecha, descripcion))


def eliminar_feriado(fecha):
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query("DELETE FROM feriados WHERE fecha=?"), (fecha,))


# ── CELDAS CON COMENTARIO / PLAN DE ACCIÓN (marca violeta en el tablero) ─────

def get_celdas_con_nota(year):
    """Claves 'kpi_id|tipo|fecha' de las celdas del año con comentario, plan de acción o acciones vinculadas."""
    ini, fin = f"{year}-01-01", f"{year}-12-31"
    claves = set()
    with conexion() as conn:
        c = conn.cursor()
        c.execute(adapt_query(
            "SELECT kpi_id, tipo, fecha FROM comentarios WHERE fecha >= ? AND fecha <= ? "
            "AND (TRIM(COALESCE(comentario,'')) <> '' OR TRIM(COALESCE(plan_accion,'')) <> '')"),
            (ini, fin))
        for r in c.fetchall():
            claves.add(f"{r[0]}|{r[1]}|{r[2]}")
        c.execute(adapt_query(
            "SELECT kpi_id, kpi_tipo, kpi_fecha FROM acciones "
            "WHERE kpi_id IS NOT NULL AND kpi_fecha >= ? AND kpi_fecha <= ?"),
            (ini, fin))
        for r in c.fetchall():
            claves.add(f"{r[0]}|{r[1]}|{r[2]}")
    return sorted(claves)
