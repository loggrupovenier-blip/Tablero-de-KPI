import os
import io
import re
import json
from datetime import datetime, date, time as dtime, timedelta
from flask import Flask, render_template, request, jsonify, send_file
from jinja2 import TemplateNotFound
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils.datetime import from_excel
from db import (
    init_db, get_elementos_ordenados, get_valores, set_valor,
    agregar_elemento, actualizar_elemento, eliminar_elemento,
    insertar_separador_despues_de, reordenar_elementos, obtener_elemento_por_id,
    get_periodos_activos, agregar_periodo_activo, eliminar_periodo_activo,
    kpi_activo_en_rango, get_valores_completos, importar_valores_masivos,
    guardar_comentario, obtener_comentario, get_acciones, crear_accion,
    actualizar_accion, eliminar_accion, get_opciones_menu, agregar_opcion_menu,
    get_valores_anio, get_todos_valores, get_todos_periodos_activos, activo_en_rango,
    upsert_valores_masivo, agregar_elementos_masivo, get_acciones_por_celda,
    eliminar_opcion_menu, get_config, set_config,
    get_feriados, get_feriados_set, agregar_feriado, eliminar_feriado, get_celdas_con_nota
)
from dates import obtener_estructura_periodos

app = Flask(__name__)
init_db()

# ── FUNCIONES AUXILIARES PARA FORMATO HH:MM:SS ──────────────────────────────
# Los valores de tipo HH:MM:SS se guardan en la BD como HORAS decimales (ej. 1:30:00 -> 1.5).

def tiempo_a_segundos(valor):
    if valor is None or valor == '':
        return None
    # Número (lo que viene de la BD): son horas decimales -> segundos
    if isinstance(valor, (int, float)) and not isinstance(valor, bool):
        return float(valor) * 3600
    val_str = str(valor).strip().replace('.', ':')
    try:
        if ':' in val_str:
            partes = val_str.split(':')
            if len(partes) == 3:
                return int(partes[0])*3600 + int(partes[1])*60 + int(partes[2])
            elif len(partes) == 2:
                return int(partes[0])*3600 + int(partes[1])*60
        return float(valor) * 3600
    except (ValueError, TypeError):
        return None

def segundos_a_tiempo(segundos):
    if segundos is None:
        return None
    try:
        total = int(round(float(segundos)))   # redondear: evita 01:04:59 por decimales flotantes
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"{h:02d}:{m:02d}:{s:02d}"
    except (ValueError, TypeError):
        return None

# ── FUNCIONES DE AGREGACIÓN ──────────────────────────────────────────────────

def calcular_valor_agregado(valores, calculo):
    if not valores:
        return None
    if calculo == 'suma':
        return sum(valores)
    elif calculo == 'promedio':
        return sum(valores) / len(valores)
    elif calculo == 'maximo':
        return max(valores)
    return None


def _a_numero(v, es_tiempo):
    if v is None or v == '':
        return None
    try:
        return tiempo_a_segundos(v) if es_tiempo else float(v)
    except (TypeError, ValueError):
        return None


def agregar_valores_periodo(kpi, dias_keys, valores_diarios_obj, valores_diarios_real, valores_diarios_gatillo):
    """dias_keys: lista de fechas 'YYYY-MM-DD' que componen el período."""
    calculo = kpi['calculo']
    es_tiempo = (kpi.get('unidad') == 'HH:MM:SS')

    vals_obj, vals_real, vals_gatillo = [], [], []
    for dia_key in dias_keys:
        n = _a_numero(valores_diarios_obj.get(dia_key), es_tiempo)
        if n is not None:
            vals_obj.append(n)
        n = _a_numero(valores_diarios_real.get(dia_key), es_tiempo)
        if n is not None:
            vals_real.append(n)
        n = _a_numero(valores_diarios_gatillo.get(dia_key), es_tiempo)
        if n is not None:
            vals_gatillo.append(n)

    return (calcular_valor_agregado(vals_obj, calculo),
            calcular_valor_agregado(vals_real, calculo),
            calcular_valor_agregado(vals_gatillo, calculo))


# ── KPI CALCULADOS POR FÓRMULA ───────────────────────────────────────────────
# La fórmula usa los códigos de otros KPI entre corchetes: [1.1] + [1.2], ([2.1] - [2.2]) / [2.1] * 100
# Operadores: + - * / y paréntesis. El cálculo se hace en el tablero (no se guarda en la BD).
# Cada fila del tablero puede tener su propia fórmula: Real, Objetivo y Gatillo.

CAMPOS_FORMULA = {'real': 'formula_real', 'obj': 'formula_obj', 'gatillo': 'formula_gatillo'}
NOMBRES_FILA = {'real': 'Real', 'obj': 'Objetivo', 'gatillo': 'Gatillo'}
_TOKEN_FORMULA = re.compile(r'\s*(?:\[([^\[\]]+)\]|(\d+(?:[.,]\d+)?)|([-+*/()]))')


def codigos_en_formula(formula):
    return [c.strip() for c in re.findall(r'\[([^\[\]]+)\]', formula or '') if c.strip()]


def analizar_formula(formula):
    """Valida la sintaxis de la fórmula. Devuelve el conjunto de códigos usados. ValueError si es inválida."""
    texto = (formula or '').strip()
    tokens = []
    pos = 0
    while pos < len(texto):
        if texto[pos:].strip() == '':
            break
        m = _TOKEN_FORMULA.match(texto, pos)
        if not m:
            raise ValueError(f"Fórmula inválida cerca de: '{texto[pos:pos + 12].strip()}'")
        if m.group(1) is not None:
            tokens.append(('ref', m.group(1).strip()))
        elif m.group(2) is not None:
            tokens.append(('num', m.group(2)))
        else:
            tokens.append(('op', m.group(3)))
        pos = m.end()

    codigos = set()
    idx = [0]

    def actual():
        return tokens[idx[0]] if idx[0] < len(tokens) else (None, None)

    def expr():
        term()
        while actual() in (('op', '+'), ('op', '-')):
            idx[0] += 1
            term()

    def term():
        factor()
        while actual() in (('op', '*'), ('op', '/')):
            idx[0] += 1
            factor()

    def factor():
        tipo, val = actual()
        if tipo is None:
            raise ValueError('La fórmula está incompleta')
        if (tipo, val) in (('op', '+'), ('op', '-')):
            idx[0] += 1
            factor()
            return
        if (tipo, val) == ('op', '('):
            idx[0] += 1
            expr()
            if actual() != ('op', ')'):
                raise ValueError('Falta cerrar un paréntesis en la fórmula')
            idx[0] += 1
            return
        if tipo in ('num', 'ref'):
            idx[0] += 1
            if tipo == 'ref':
                codigos.add(val)
            return
        raise ValueError(f"Fórmula inválida: '{val}' fuera de lugar")

    expr()
    if idx[0] < len(tokens):
        raise ValueError(f"Fórmula inválida: '{tokens[idx[0]][1]}' fuera de lugar")
    if not codigos:
        raise ValueError('La fórmula debe usar al menos un KPI, ej.: [1.1] + [1.2]')
    return codigos


def validar_formula_kpi(codigo, formula, formulas_por_codigo, permitir_propio=False):
    """formulas_por_codigo: {codigo: formula de la misma fila} de los OTROS KPI. Devuelve la fórmula limpia.
    permitir_propio: en la fórmula de Gatillo el propio código significa 'mi Objetivo'."""
    formula = (formula or '').strip()
    if not formula:
        return ''
    if len(formula) > 1000:
        raise ValueError('La fórmula es demasiado larga')
    refs = analizar_formula(formula)
    for c in refs:
        if c == codigo:
            if permitir_propio:
                continue
            raise ValueError(f'La fórmula no puede usar el mismo KPI [{c}]')
        if c not in formulas_por_codigo:
            raise ValueError(f'La fórmula usa el código [{c}], que no existe en el maestro')
    # Referencias circulares (A usa B y B usa A, directa o indirectamente)
    pendientes, vistos = [r for r in refs if r != codigo], set()
    while pendientes:
        c = pendientes.pop()
        if c in vistos:
            continue
        vistos.add(c)
        for r in codigos_en_formula(formulas_por_codigo.get(c)):
            if r == codigo:
                raise ValueError(f'Referencia circular: [{c}] ya usa a [{codigo}] en su fórmula')
            pendientes.append(r)
    return formula


def validar_formulas_elemento(data, otros_kpis):
    """Valida las fórmulas de Real, Objetivo y Gatillo (modifica data).
    otros_kpis: lista de los demás KPI (dicts con codigo y formula_*)."""
    if (data.get('tipo') or 'kpi') != 'kpi':
        for campo in CAMPOS_FORMULA.values():
            data[campo] = ''
        return
    codigo = (data.get('codigo') or '').strip()
    for tipo, campo in CAMPOS_FORMULA.items():
        if not (data.get(campo) or '').strip():
            data[campo] = ''
            continue
        mapa = {k['codigo']: k.get(campo) or '' for k in otros_kpis if k.get('codigo') and k['codigo'] != codigo}
        try:
            data[campo] = validar_formula_kpi(codigo, data.get(campo), mapa, permitir_propio=(tipo == 'gatillo'))
        except ValueError as e:
            raise ValueError(f'Fórmula de {NOMBRES_FILA[tipo]}: {e}')


def formulas_de(kpi):
    return [kpi.get(campo) or '' for campo in CAMPOS_FORMULA.values()]


def _preparar_formula(data, elemento_id=None):
    """Valida y normaliza las fórmulas del elemento que se va a guardar (modifica data)."""
    otros = [e for e in get_elementos_ordenados() if e['tipo'] == 'kpi' and e['id'] != elemento_id]
    validar_formulas_elemento(data, otros)


@app.route('/')
def index():
    return render_template('tablero.html')


@app.route('/maestro')
def maestro():
    return render_template('maestro.html')


@app.route('/api/ultimo_accidente', methods=['GET'])
def leer_ultimo_accidente():
    crudo = get_config('ultimo_accidente')
    try:
        return jsonify(json.loads(crudo) if crudo else {})
    except ValueError:
        return jsonify({})


@app.route('/api/ultimo_accidente', methods=['PUT'])
def guardar_ultimo_accidente():
    data = request.json or {}
    fecha = (data.get('fecha') or '').strip()
    operario = (data.get('operario') or '').strip()
    resumen = (data.get('resumen') or '').strip()
    link = (data.get('link') or '').strip()
    if not (fecha and operario and resumen and link):
        return jsonify({'error': 'Todos los campos son obligatorios'}), 400
    try:
        datetime.strptime(fecha, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error': 'Fecha inválida (use AAAA-MM-DD)'}), 400
    if not re.match(r'^https?://\S+$', link, re.IGNORECASE) or len(link) > 2000:
        return jsonify({'error': 'El link debe comenzar con http:// o https://'}), 400
    if len(operario) > 200 or len(resumen) > 5000:
        return jsonify({'error': 'Texto demasiado largo'}), 400
    set_config('ultimo_accidente', json.dumps(
        {'fecha': fecha, 'operario': operario, 'resumen': resumen, 'link': link}))
    set_config('fecha_ultimo_accidente', fecha)   # el contador de "Días" usa la misma fecha
    return jsonify({'ok': True})


MS_TEXTOS = ('alerta', 'que_paso', 'acciones', 'causas')
MS_NUMEROS = ('pir_fat', 'pir_lti', 'pir_mdi', 'pir_mti', 'pir_fai', 'pir_inc',
              'sif_lti', 'sif_mdi', 'sif_mti', 'sif_fai', 'sif_inc',
              'der_actual', 'der_potencial', 'der_precursor', 'der_total')


@app.route('/minuto_seguridad')
def minuto_seguridad_pagina():
    try:
        return render_template('minuto_seguridad.html')
    except TemplateNotFound:
        return ('Falta el archivo templates/minuto_seguridad.html en el servidor. Agregalo a la carpeta templates y volvé a desplegar.', 500)


@app.route('/api/minuto_seguridad', methods=['GET'])
def leer_minuto_seguridad():
    crudo = get_config('minuto_seguridad_datos')
    try:
        return jsonify(json.loads(crudo) if crudo else {})
    except ValueError:
        return jsonify({})


@app.route('/api/minuto_seguridad', methods=['PUT'])
def guardar_minuto_seguridad():
    data = request.json or {}
    semaforo = data.get('semaforo') or ''
    if semaforo not in ('', 'rojo', 'amarillo', 'verde'):
        return jsonify({'error': 'Color de semáforo inválido'}), 400
    limpio = {'semaforo': semaforo}
    for clave in MS_TEXTOS:
        texto = str(data.get(clave) or '')
        if len(texto) > 5000:
            return jsonify({'error': 'Texto demasiado largo (máximo 5000 caracteres)'}), 400
        limpio[clave] = texto
    numeros = data.get('numeros') or {}
    if not isinstance(numeros, dict):
        return jsonify({'error': 'Números inválidos'}), 400
    limpio['numeros'] = {}
    for clave, valor in numeros.items():
        if clave not in MS_NUMEROS:
            return jsonify({'error': 'Campo numérico desconocido'}), 400
        valor = str(valor or '').strip()
        if valor and not re.match(r'^-?\d{1,9}([.,]\d{1,2})?$', valor):
            return jsonify({'error': 'Solo se permiten números'}), 400
        limpio['numeros'][clave] = valor
    set_config('minuto_seguridad_datos', json.dumps(limpio))
    return jsonify({'ok': True})


@app.route('/feriados')
def feriados_pagina():
    return render_template('feriados.html')


@app.route('/api/feriados', methods=['GET'])
def listar_feriados():
    year = request.args.get('year', type=int)
    return jsonify(get_feriados(year))


@app.route('/api/feriados', methods=['POST'])
def crear_feriado():
    data = request.json or {}
    fecha = (data.get('fecha') or '').strip()
    try:
        datetime.strptime(fecha, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error': 'Fecha inválida (use AAAA-MM-DD)'}), 400
    agregar_feriado(fecha, (data.get('descripcion') or '').strip())
    return jsonify({'ok': True})


@app.route('/api/feriados/<fecha>', methods=['DELETE'])
def borrar_feriado(fecha):
    eliminar_feriado(fecha)
    return jsonify({'ok': True})


@app.route('/accion_log')
def accion_log():
    return render_template('accion_log.html')


@app.route('/api/tablero')
def api_tablero():
    try:
        year = int(request.args.get('year', datetime.now().year))
        tipo_reunion = request.args.get('tipo', 'diaria')
        feriados = get_feriados_set(year)
        periodos, meses_unicos = obtener_estructura_periodos(year, tipo_reunion, feriados)

        periodos_json = []
        claves = []        # fecha_inicio 'YYYY-MM-DD' de cada período
        dias_por_periodo = []
        for p in periodos:
            periodos_json.append({
                'nombre': p['nombre'],
                'nombre_sub': p.get('nombre_sub', ''),
                'fecha_inicio': p['fecha_inicio'].isoformat(),
                'fecha_fin': p['fecha_fin'].isoformat(),
                'clase_mes': p['clase_mes']
            })
            claves.append(p['fecha_inicio'].strftime('%Y-%m-%d'))
            dias_por_periodo.append([d.strftime('%Y-%m-%d') for d in p['dias']])

        elementos = get_elementos_ordenados()
        periodos_activos = get_todos_periodos_activos()      # 1 consulta para todos los KPIs
        valores_anio = get_valores_anio(year)                # 1 consulta para todos los valores

        if periodos:
            rango_inicio = periodos[0]['fecha_inicio'].date().isoformat()
            rango_fin = periodos[-1]['fecha_fin'].date().isoformat()
        else:
            rango_inicio = rango_fin = f"{year}-01-01"

        elementos_filtrados = []
        for elem in elementos:
            if elem['tipo'] == 'separador':
                elementos_filtrados.append(elem)
            elif elem['tipo'] == 'kpi':
                periodicidad_str = (elem.get('periodicidad') or '').strip().lower()
                if periodicidad_str:
                    periodicidades = [p.strip() for p in periodicidad_str.split(',') if p.strip()]
                    if tipo_reunion not in periodicidades:
                        continue
                if not activo_en_rango(periodos_activos.get(elem['id']), rango_inicio, rango_fin):
                    continue
                elementos_filtrados.append(elem)

        valores_obj = {}
        valores_real = {}
        valores_gatillo = {}
        vacio = ({}, {}, {})

        def valores_por_periodo(kpi):
            obj_guardado, real_guardado, gatillo_guardado = valores_anio.get(kpi['id'], vacio)
            obj_por_periodo = {}
            real_por_periodo = {}
            gatillo_por_periodo = {}

            es_tiempo = (kpi.get('unidad') == 'HH:MM:SS')

            if tipo_reunion == 'diaria':
                for fecha_key in claves:
                    for origen, destino in ((obj_guardado, obj_por_periodo),
                                            (real_guardado, real_por_periodo),
                                            (gatillo_guardado, gatillo_por_periodo)):
                        v = origen.get(fecha_key, '')
                        destino[fecha_key] = segundos_a_tiempo(tiempo_a_segundos(v)) if es_tiempo and v != '' else v
            else:
                for fecha_key, dias_keys in zip(claves, dias_por_periodo):
                    try:
                        obj_calc, real_calc, gatillo_calc = agregar_valores_periodo(
                            kpi, dias_keys, obj_guardado, real_guardado, gatillo_guardado
                        )
                    except Exception as e:
                        import traceback
                        traceback.print_exc()
                        print(f"Error agregando período '{fecha_key}' del KPI {kpi.get('id')}: {e}")
                        obj_calc = real_calc = gatillo_calc = None

                    for calc, destino in ((obj_calc, obj_por_periodo),
                                          (real_calc, real_por_periodo),
                                          (gatillo_calc, gatillo_por_periodo)):
                        if calc is None:
                            destino[fecha_key] = ''
                        else:
                            destino[fecha_key] = segundos_a_tiempo(calc) if es_tiempo else calc

            return obj_por_periodo, real_por_periodo, gatillo_por_periodo

        for kpi in elementos_filtrados:
            if kpi['tipo'] != 'kpi':
                continue
            obj_por_periodo, real_por_periodo, gatillo_por_periodo = valores_por_periodo(kpi)
            valores_obj[kpi['id']] = obj_por_periodo
            valores_real[kpi['id']] = real_por_periodo
            valores_gatillo[kpi['id']] = gatillo_por_periodo

        # KPI que usan las fórmulas pero no se muestran en este tablero: se envían aparte para poder calcular
        kpis_por_codigo = {e['codigo']: e for e in elementos if e['tipo'] == 'kpi' and e['codigo']}
        ids_tablero = {e['id'] for e in elementos_filtrados if e['tipo'] == 'kpi'}
        pendientes = [e for e in elementos_filtrados if e['tipo'] == 'kpi' and any(formulas_de(e))]
        vistos = set()
        kpis_ref, valores_ref = {}, {}
        while pendientes:
            k = pendientes.pop()
            for cod in {c for f in formulas_de(k) for c in codigos_en_formula(f)}:
                ref = kpis_por_codigo.get(cod)
                if not ref or ref['id'] in vistos:
                    continue
                vistos.add(ref['id'])
                if ref['id'] not in ids_tablero:
                    kpis_ref[ref['id']] = ref
                    valores_ref[ref['id']] = list(valores_por_periodo(ref))
                if any(formulas_de(ref)):
                    pendientes.append(ref)

        return jsonify({
            'periodos': periodos_json,
            'elementos': elementos_filtrados,
            'valoresObj': valores_obj,
            'valoresReal': valores_real,
            'valoresGatillo': valores_gatillo,
            'kpisRef': kpis_ref,
            'valoresRef': valores_ref,
            'mesesUnicos': meses_unicos,
            'celdasConNota': get_celdas_con_nota(year),
            'yearActual': datetime.now().year,
            'mesActual': datetime.now().month
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/valor', methods=['POST'])
def save_valor():
    try:
        data = request.json
        valor = data['valor']

        if valor is not None and valor != '' and ':' in str(valor):
            segundos = tiempo_a_segundos(valor)
            if segundos is not None:
                valor = segundos / 3600.0

        # Asegurar que el ID sea entero para PostgreSQL
        kpi_id = int(data['kpi_id'])
        set_valor(kpi_id, data['fecha'], data['tipo'], valor)
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/elementos', methods=['GET'])
def api_list_elementos():
    elementos = get_elementos_ordenados()
    return jsonify(elementos)


@app.route('/api/elemento/<int:elemento_id>', methods=['GET'])
def api_get_elemento(elemento_id):
    elem = obtener_elemento_por_id(elemento_id)
    return jsonify(elem)


@app.route('/api/elemento', methods=['POST'])
def api_create_elemento():
    data = request.json
    try:
        _preparar_formula(data)
        new_id = agregar_elemento(data)
        return jsonify({'id': new_id})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/elemento/<int:elemento_id>', methods=['PUT'])
def api_update_elemento(elemento_id):
    data = request.json
    try:
        _preparar_formula(data, elemento_id)
        actualizar_elemento(elemento_id, data)
        return jsonify({'ok': True})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/elemento/<int:elemento_id>', methods=['DELETE'])
def api_delete_elemento(elemento_id):
    eliminar_elemento(elemento_id)
    return jsonify({'ok': True})


@app.route('/api/separador', methods=['POST'])
def api_insertar_separador():
    data = request.json
    elemento_id = data.get('after_id')
    titulo = data.get('titulo', '---')
    if elemento_id:
        insertar_separador_despues_de(elemento_id, titulo)
    else:
        from db import agregar_elemento
        agregar_elemento({
            'tipo': 'separador',
            'descripcion': titulo,
            'codigo': None, 'duenio': '', 'unidad': '', 'calculo': '',
            'polaridad': '', 'definicion': '', 'objetivo': '', 'forma_calculo': '',
            'excluye': '', 'periodicidad': '', 'fuente_info': '', 'es_critico': 'no'
        })
    return jsonify({'ok': True})


@app.route('/api/reordenar', methods=['POST'])
def api_reordenar():
    ordenes = request.json.get('ordenes', [])
    reordenar_elementos(ordenes)
    return jsonify({'ok': True})


@app.route('/api/elemento/<int:kpi_id>/periodos', methods=['GET'])
def api_get_periodos(kpi_id):
    return jsonify(get_periodos_activos(kpi_id))


@app.route('/api/elemento/<int:kpi_id>/periodos', methods=['POST'])
def api_agregar_periodo(kpi_id):
    data = request.json
    new_id = agregar_periodo_activo(kpi_id, data['fecha_inicio'], data['fecha_fin'])
    return jsonify({'id': new_id})


@app.route('/api/periodo/<int:periodo_id>', methods=['DELETE'])
def api_eliminar_periodo(periodo_id):
    eliminar_periodo_activo(periodo_id)
    return jsonify({'ok': True})


@app.route('/api/comentario', methods=['POST'])
def guardar_comentario_route():
    data = request.json
    guardar_comentario(
        kpi_id=data['kpi_id'],
        fecha=data['fecha'],
        tipo=data['tipo'],
        comentario=data.get('comentario', ''),
        plan_accion=data.get('plan_accion', '')
    )
    return jsonify({'ok': True})


@app.route('/api/comentario/<int:kpi_id>/<fecha>/<tipo>', methods=['GET'])
def obtener_comentario_route(kpi_id, fecha, tipo):
    return jsonify(obtener_comentario(kpi_id, fecha, tipo))


@app.route('/api/acciones', methods=['GET'])
def listar_acciones():
    return jsonify(get_acciones())


@app.route('/api/acciones/celda/<int:kpi_id>/<fecha>/<tipo>', methods=['GET'])
def listar_acciones_celda(kpi_id, fecha, tipo):
    return jsonify(get_acciones_por_celda(kpi_id, fecha, tipo))


@app.route('/api/accion', methods=['POST'])
def crear_accion_route():
    data = request.json
    try:
        accion_id = crear_accion(data)
        return jsonify({'id': accion_id})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/accion/<int:accion_id>', methods=['PUT'])
def actualizar_accion_route(accion_id):
    data = request.json
    try:
        actualizar_accion(accion_id, data)
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/accion/<int:accion_id>', methods=['DELETE'])
def eliminar_accion_route(accion_id):
    eliminar_accion(accion_id)
    return jsonify({'ok': True})


@app.route('/api/opciones_menu', methods=['GET'])
def get_opciones_menu_route():
    return jsonify(get_opciones_menu())


@app.route('/api/opcion_menu', methods=['POST'])
def agregar_opcion_menu_route():
    data = request.json
    agregar_opcion_menu(data['categoria'], data['valor'])
    return jsonify({'ok': True})


CLAVES_CONFIG = {'fecha_ultimo_accidente'}


@app.route('/api/config/<clave>', methods=['GET'])
def leer_config(clave):
    if clave not in CLAVES_CONFIG:
        return jsonify({'error': 'Clave no válida'}), 404
    return jsonify({'valor': get_config(clave)})


@app.route('/api/config/<clave>', methods=['PUT'])
def guardar_config(clave):
    if clave not in CLAVES_CONFIG:
        return jsonify({'error': 'Clave no válida'}), 404
    valor = (request.json or {}).get('valor') or ''
    if valor:
        try:
            datetime.strptime(valor, '%Y-%m-%d')
        except ValueError:
            return jsonify({'error': 'Fecha inválida (use AAAA-MM-DD)'}), 400
    set_config(clave, valor)
    return jsonify({'ok': True})


@app.route('/api/opcion_menu', methods=['DELETE'])
def eliminar_opcion_menu_route():
    data = request.json
    eliminar_opcion_menu(data['categoria'], data['valor'])
    return jsonify({'ok': True})


def estilo_excel(wb, ws, titulo=None):
    try:
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="2C3E50", end_color="2C3E50", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        body_alignment = Alignment(horizontal="center", vertical="center")
        thin_border = Border(
            left=Side(style='thin'), right=Side(style='thin'),
            top=Side(style='thin'), bottom=Side(style='thin')
        )
        if ws.max_row > 0 and ws.max_column > 0:
            for col in range(1, ws.max_column + 1):
                cell = ws.cell(row=1, column=col)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_alignment
                cell.border = thin_border
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = body_alignment
        # Ancho de columnas en una sola pasada
        anchos = {}
        for fila in ws.iter_rows(values_only=True):
            for idx, v in enumerate(fila, start=1):
                if v:
                    largo = len(str(v))
                    if largo > anchos.get(idx, 0):
                        anchos[idx] = largo
        for col in range(1, ws.max_column + 1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = min(anchos.get(col, 0) + 2, 40)
        if titulo and ws.max_row > 0:
            ws.insert_rows(0)
            ws.cell(row=1, column=1, value=titulo)
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ws.max_column)
            title_cell = ws.cell(row=1, column=1)
            title_cell.font = Font(bold=True, size=14)
            title_cell.alignment = Alignment(horizontal="center", vertical="center")
            title_cell.fill = PatternFill(start_color="ECF0F1", end_color="ECF0F1", fill_type="solid")
    except Exception as e:
        print(f"Error al aplicar estilos: {e}")


@app.route('/api/exportar/maestro', methods=['GET'])
def exportar_maestro():
    try:
        elementos = get_elementos_ordenados()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Maestro KPI"
        headers = ['id', 'tipo', 'codigo', 'descripcion', 'duenio', 'tipo_dato', 'calculo',
                   'polaridad', 'definicion', 'objetivo', 'forma_calculo', 'excluye',
                   'periodicidad', 'fuente_info', 'es_critico', 'orden',
                   'formula_real', 'formula_obj', 'formula_gatillo', 'unidad']
        ws.append(headers)
        for elem in elementos:
            ws.append([
                elem.get('id', ''), elem.get('tipo', ''), elem.get('codigo') or '',
                elem.get('descripcion') or '', elem.get('duenio') or '', elem.get('unidad') or '',
                elem.get('calculo') or '', elem.get('polaridad') or '', elem.get('definicion') or '',
                elem.get('objetivo') or '', elem.get('forma_calculo') or '', elem.get('excluye') or '',
                elem.get('periodicidad') or '', elem.get('fuente_info') or '',
                elem.get('es_critico') or 'no', elem.get('orden') or 0,
                elem.get('formula_real') or '', elem.get('formula_obj') or '', elem.get('formula_gatillo') or '',
                elem.get('unidad_medida') or ''
            ])
        estilo_excel(wb, ws, "MAESTRO DE KPI - Exportación")
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='maestro_kpi.xlsx')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/exportar/valores', methods=['GET'])
def exportar_valores():
    try:
        kpis = get_elementos_ordenados()
        kpis_kpi = [k for k in kpis if k['tipo'] == 'kpi']
        todos = get_todos_valores()      # 1 sola consulta para todos los KPIs
        wb = openpyxl.Workbook()
        ws_flat = wb.active
        ws_flat.title = "Valores"
        ws_flat.append(['kpi_id', 'codigo', 'descripcion', 'fecha', 'tipo', 'valor'])
        ws_summary = wb.create_sheet("Resumen por KPI")
        ws_summary.append(['Código', 'Descripción', 'Dueño', 'Tipo de Dato', 'Unidad', 'Cálculo', 'Polaridad', 'Total Obj', 'Total Real', 'Total Gatillo'])
        total_importados = 0
        for kpi in kpis_kpi:
            try:
                obj_data, real_data, gatillo_data = todos.get(kpi['id'], ({}, {}, {}))
                base = [kpi['id'], kpi.get('codigo') or '', kpi.get('descripcion') or '']
                for tipo, datos in (('obj', obj_data), ('real', real_data), ('gatillo', gatillo_data)):
                    for fecha, valor in sorted(datos.items()):
                        if valor is not None and valor != '':
                            ws_flat.append(base + [fecha, tipo, float(valor)])   # el 0 también se exporta
                            total_importados += 1
                total_obj = sum(float(v) for v in obj_data.values() if v is not None and v != '')
                total_real = sum(float(v) for v in real_data.values() if v is not None and v != '')
                total_gatillo = sum(float(v) for v in gatillo_data.values() if v is not None and v != '')
                ws_summary.append([kpi.get('codigo') or '', kpi.get('descripcion') or '', kpi.get('duenio') or '', kpi.get('unidad') or '', kpi.get('unidad_medida') or '', kpi.get('calculo') or '', kpi.get('polaridad') or '', total_obj, total_real, total_gatillo])
            except Exception as e:
                print(f"Error procesando KPI {kpi.get('id')}: {e}")
                continue
        estilo_excel(wb, ws_flat, f"VALORES - Total: {total_importados} registros")
        estilo_excel(wb, ws_summary, "RESUMEN POR KPI")
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='valores_kpi.xlsx')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


# ── Helpers de importación ───────────────────────────────────────────────────

def _texto(v):
    """Celda -> texto limpio (sin '1.0' para números enteros)."""
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _fila_encabezado(ws, clave='codigo'):
    """Las exportaciones/plantillas traen una fila de título arriba: ubica la fila de encabezados."""
    for i, fila in enumerate(ws.iter_rows(min_row=1, max_row=5, values_only=True), start=1):
        if any(isinstance(c, str) and c.strip().lower() == clave for c in fila):
            return i
    return 1


def _completar(row, n):
    row = tuple(row)
    return row + (None,) * (n - len(row)) if len(row) < n else row


def normalizar_fecha(raw):
    """Devuelve 'YYYY-MM-DD' desde fecha de Excel, texto ISO o dd/mm/yyyy. '' si no es válida."""
    if raw is None:
        return ''
    try:
        if isinstance(raw, datetime):
            return raw.date().isoformat()
        if isinstance(raw, date):
            return raw.isoformat()
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return from_excel(raw).date().isoformat()
        s = str(raw).strip()
        m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})', s)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        m = re.match(r'^(\d{1,2})[/-](\d{1,2})[/-](\d{4})', s)
        if m:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
    except (ValueError, TypeError, OverflowError):
        pass
    return ''


def parsear_valor_importado(raw):
    """Celda -> valor numérico (horas decimales para HH:MM:SS). None si está vacía. ValueError si es inválida."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError('valor inválido')
    if isinstance(raw, (int, float)):      # incluye el 0
        return float(raw)
    if isinstance(raw, dtime):
        return raw.hour + raw.minute / 60 + raw.second / 3600
    if isinstance(raw, timedelta):
        return raw.total_seconds() / 3600
    s = str(raw).strip()
    if s == '':
        return None
    if ':' in s:
        segundos = tiempo_a_segundos(s)
        if segundos is None:
            raise ValueError('valor inválido')
        return segundos / 3600.0
    if ',' in s and '.' not in s:
        s = s.replace(',', '.')
    return float(s)


@app.route('/api/importar/maestro', methods=['POST'])
def importar_maestro():
    if 'file' not in request.files:
        return jsonify({'error': 'No se envió ningún archivo'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'Nombre de archivo vacío'}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(file.read()), data_only=True)
        ws = wb.active
        fila_enc = _fila_encabezado(ws, 'codigo')
        a_insertar = []
        errores = []
        existentes = get_elementos_ordenados()
        codigos_existentes = {e['codigo'] for e in existentes if e['tipo'] == 'kpi' and e['codigo']}
        # Columnas de fórmulas: se ubican por nombre de encabezado
        encabezados = next(ws.iter_rows(min_row=fila_enc, max_row=fila_enc, values_only=True), ()) or ()
        col = {(_texto(h).lower()): i for i, h in enumerate(encabezados) if h is not None}
        # Unidad escrita: solo en archivos nuevos (con columna 'tipo_dato'). En los archivos
        # anteriores la columna 'unidad' era el Tipo de Dato y se lee por posición, como siempre.
        col_unidad = col.get('unidad') if 'tipo_dato' in col else None
        def leer_formulas(row):
            res = {campo: (_texto(row[col[campo]]) if campo in col and col[campo] < len(row) else '')
                   for campo in CAMPOS_FORMULA.values()}
            # Archivos de la versión anterior: columnas 'formula' y 'formula_tipos'
            if 'formula' in col and not any(res.values()):
                f = _texto(row[col['formula']]) if col['formula'] < len(row) else ''
                tipos = (_texto(row[col['formula_tipos']]).lower()
                         if 'formula_tipos' in col and col['formula_tipos'] < len(row) else '') or 'real'
                for tipo, campo in CAMPOS_FORMULA.items():
                    if tipo in tipos:
                        res[campo] = f
            return res
        for row_num, row in enumerate(ws.iter_rows(min_row=fila_enc + 1, values_only=True), start=fila_enc + 1):
            if not row or all(cell is None for cell in row):
                continue
            row = _completar(row, max(16, len(encabezados)))
            try:
                elem_data = {
                    'tipo': _texto(row[1]).lower() or 'kpi', 'codigo': _texto(row[2]) or None,
                    'descripcion': _texto(row[3]), 'duenio': _texto(row[4]),
                    'unidad': _texto(row[5]), 'calculo': _texto(row[6]).lower(),
                    'polaridad': _texto(row[7]), 'definicion': _texto(row[8]),
                    'objetivo': _texto(row[9]), 'forma_calculo': _texto(row[10]),
                    'excluye': _texto(row[11]), 'periodicidad': _texto(row[12]).lower(),
                    'fuente_info': _texto(row[13]), 'es_critico': _texto(row[14]).lower().replace('í', 'i') or 'no',
                    'unidad_medida': _texto(row[col_unidad]) if col_unidad is not None else '',
                    **leer_formulas(row),
                }
                if elem_data['tipo'] not in ('kpi', 'separador'):
                    errores.append(f"Fila {row_num}: Tipo inválido '{elem_data['tipo']}'")
                    continue
                if elem_data['tipo'] == 'kpi':
                    if not elem_data['codigo']:
                        errores.append(f"Fila {row_num}: El código es obligatorio para KPIs")
                        continue
                    if elem_data['codigo'] in codigos_existentes:
                        errores.append(f"Fila {row_num}: El código '{elem_data['codigo']}' ya existe")
                        continue
                    if not elem_data['descripcion']:
                        errores.append(f"Fila {row_num}: La descripción es obligatoria")
                        continue
                    codigos_existentes.add(elem_data['codigo'])
                a_insertar.append((row_num, elem_data))
            except Exception as e:
                errores.append(f"Fila {row_num}: {str(e)}")
        # Fórmulas: pueden usar KPI existentes o de este mismo archivo
        todos_kpis = [e for e in existentes if e['tipo'] == 'kpi' and e['codigo']] + \
                     [dict(d) for _, d in a_insertar if d['tipo'] == 'kpi']
        validos = []
        for row_num, d in a_insertar:
            try:
                validar_formulas_elemento(d, todos_kpis)
            except ValueError as e:
                errores.append(f"Fila {row_num}: {str(e)}")
                continue
            validos.append(d)
        importados = agregar_elementos_masivo(validos)    # una sola transacción
        return jsonify({'ok': True, 'importados': importados, 'errores': errores})
    except Exception as e:
        return jsonify({'error': f'Error al procesar el archivo: {str(e)}'}), 400


@app.route('/api/importar/valores', methods=['POST'])
def importar_valores():
    if 'file' not in request.files:
        return jsonify({'error': 'No se envió ningún archivo'}), 400
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'Nombre de archivo vacío'}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(file.read()), data_only=True)
        ws = wb.active
        fila_enc = _fila_encabezado(ws, 'codigo')
        elementos = get_elementos_ordenados()
        codigo_to_id = {e['codigo']: e['id'] for e in elementos if e['tipo'] == 'kpi' and e['codigo']}
        registros = []
        errores = []
        for row_num, row in enumerate(ws.iter_rows(min_row=fila_enc + 1, values_only=True), start=fila_enc + 1):
            if not row or all(cell is None for cell in row):
                continue
            row = _completar(row, 6)
            try:
                codigo = _texto(row[1])
                fecha = normalizar_fecha(row[3])
                tipo = _texto(row[4]).lower()
                if not codigo or codigo not in codigo_to_id:
                    errores.append(f"Fila {row_num}: Código '{codigo}' no encontrado")
                    continue
                if not fecha:
                    errores.append(f"Fila {row_num}: Fecha vacía o inválida")
                    continue
                if tipo not in ['obj', 'real', 'gatillo']:
                    errores.append(f"Fila {row_num}: Tipo inválido '{tipo}'")
                    continue
                try:
                    valor = parsear_valor_importado(row[5])
                except ValueError:
                    errores.append(f"Fila {row_num}: Valor '{row[5]}' no es válido")
                    continue
                if valor is not None:
                    registros.append((codigo_to_id[codigo], fecha, tipo, valor))
            except Exception as e:
                errores.append(f"Fila {row_num}: {str(e)}")
        upsert_valores_masivo(registros)     # una sola transacción
        return jsonify({'ok': True, 'importados': len(registros), 'errores': errores})
    except Exception as e:
        return jsonify({'error': f'Error al procesar el archivo: {str(e)}'}), 400


@app.route('/api/plantilla/maestro', methods=['GET'])
def plantilla_maestro():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plantilla Maestro KPI"
    headers = ['id', 'tipo', 'codigo', 'descripcion', 'duenio', 'tipo_dato', 'calculo', 'polaridad', 'definicion', 'objetivo', 'forma_calculo', 'excluye', 'periodicidad', 'fuente_info', 'es_critico', 'orden', 'formula_real', 'formula_obj', 'formula_gatillo', 'unidad']
    ws.append(headers)
    ws.append(['', 'kpi', '1.1', 'Lesiones con tarea modificada', 'Ref Seguridad', '#', 'suma', '▼', 'Número de lesiones', 'Reducir a 0', 'Suma', 'Ninguna', 'diaria', 'Registro interno', 'no', '', '', '', '', 'Accidentes'])
    ws.append(['', 'separador', '', 'SEGURIDAD', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', ''])
    ws.append(['', 'kpi', '1.2', 'Días sin accidentes', 'Ref Seguridad', '#', 'suma', '▲', 'Días consecutivos', 'Mantener', 'Conteo', 'Ninguna', 'diaria', 'Registro', 'no', '', '', '', '', 'Días'])
    estilo_excel(wb, ws, "PLANTILLA MAESTRO KPI")
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='plantilla_maestro_kpi.xlsx')


@app.route('/api/plantilla/valores', methods=['GET'])
def plantilla_valores():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Plantilla Valores"
    ws.append(['kpi_id', 'codigo', 'descripcion', 'fecha', 'tipo', 'valor'])
    ws.append(['', '1.1', 'Lesiones con tarea modificada', '2026-01-01', 'obj', '0'])
    ws.append(['', '1.1', 'Lesiones con tarea modificada', '2026-01-01', 'real', '0'])
    estilo_excel(wb, ws, "PLANTILLA VALORES KPI")
    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='plantilla_valores_kpi.xlsx')


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=True, host='0.0.0.0', port=port)
