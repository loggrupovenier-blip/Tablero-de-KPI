import os
import webbrowser
from threading import Timer
from flask import Flask, render_template, request, jsonify, send_file
from datetime import datetime
import io
import json
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils.dataframe import dataframe_to_rows
import pandas as pd
from db import (
    init_db, get_elementos_ordenados, get_valores, set_valor,
    agregar_elemento, actualizar_elemento, eliminar_elemento,
    insertar_separador_despues_de, reordenar_elementos, obtener_elemento_por_id,
    get_periodos_activos, agregar_periodo_activo, eliminar_periodo_activo,
    kpi_activo_en_rango, get_valores_completos, importar_valores_masivos,
    guardar_comentario, obtener_comentario, get_acciones, crear_accion,
    actualizar_accion, eliminar_accion, get_opciones_menu, agregar_opcion_menu,
    get_valores_multiples # <-- Importamos la nueva función
)
from dates import obtener_estructura_periodos

app = Flask(__name__)
init_db()

# ── FUNCIONES AUXILIARES PARA FORMATO HH:MM:SS ──────────────────────────────

def tiempo_a_segundos(valor):
    if valor is None or valor == '':
        return None
    val_str = str(valor).replace('.', ':')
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
        segundos = float(segundos)
        h = int(segundos // 3600)
        m = int((segundos % 3600) // 60)
        s = int(segundos % 60)
        return f"{h:02d}:{m:02d}:{s:02d}"
    except (ValueError, TypeError):
        return None

# ── FUNCIONES DE AGREGACIÓN ──────────────────────────────────────────────────

def calcular_valor_agregado(valores, calculo):
    if not valores: return None
    if calculo == 'suma': return sum(valores)
    elif calculo == 'promedio':
        if len(valores) == 0: return None
        return sum(valores) / len(valores)
    elif calculo == 'maximo': return max(valores)
    return None


def agregar_valores_periodo(kpi, periodo, valores_diarios_obj, valores_diarios_real, valores_diarios_gatillo):
    dias_del_periodo = periodo['dias']
    calculo = kpi['calculo']
    es_tiempo = (kpi.get('unidad') == 'HH:MM:SS')
    
    vals_obj = []
    vals_real = []
    vals_gatillo = []
    
    for dia in dias_del_periodo:
        dia_key = dia.split('T')[0] if isinstance(dia, str) and 'T' in dia else dia
        
        v_obj = valores_diarios_obj.get(dia_key)
        v_real = valores_diarios_real.get(dia_key)
        v_gat = valores_diarios_gatillo.get(dia_key)
        
        if v_obj is not None and v_obj != '':
            try: vals_obj.append(tiempo_a_segundos(v_obj) if es_tiempo else float(v_obj))
            except (TypeError, ValueError): pass
        if v_real is not None and v_real != '':
            try: vals_real.append(tiempo_a_segundos(v_real) if es_tiempo else float(v_real))
            except (TypeError, ValueError): pass
        if v_gat is not None and v_gat != '':
            try: vals_gatillo.append(tiempo_a_segundos(v_gat) if es_tiempo else float(v_gat))
            except (TypeError, ValueError): pass
    
    obj_agregado = calcular_valor_agregado(vals_obj, calculo)
    real_agregado = calcular_valor_agregado(vals_real, calculo)
    gatillo_agregado = calcular_valor_agregado(vals_gatillo, calculo)
    
    return obj_agregado, real_agregado, gatillo_agregado


@app.route('/')
def index():
    return render_template('tablero.html')


@app.route('/maestro')
def maestro():
    return render_template('maestro.html')


@app.route('/accion_log')
def accion_log():
    return render_template('accion_log.html')


@app.route('/api/tablero')
def api_tablero():
    try:
        year = int(request.args.get('year', datetime.now().year))
        tipo_reunion = request.args.get('tipo', 'diaria')
        periodos, meses_unicos = obtener_estructura_periodos(year, tipo_reunion)
        
        periodos_json = []
        for p in periodos:
            periodos_json.append({
                'nombre': p['nombre'],
                'nombre_sub': p.get('nombre_sub', ''),
                'fecha_inicio': p['fecha_inicio'].isoformat(),
                'fecha_fin': p['fecha_fin'].isoformat(),
                'dias': [d.isoformat() for d in p['dias']],
                'clase_mes': p['clase_mes']
            })
        
        elementos = get_elementos_ordenados()
        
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
                if not kpi_activo_en_rango(elem['id'], rango_inicio, rango_fin):
                    continue
                elementos_filtrados.append(elem)
        
        kpis_filtrados = [e for e in elementos_filtrados if e['tipo'] == 'kpi']
        kpis_ids = [k['id'] for k in kpis_filtrados]
        
        # OPTIMIZACIÓN: Traemos todos los valores en una sola consulta
        valores_por_kpi = get_valores_multiples(kpis_ids, year)

        valores_obj = {}
        valores_real = {}
        valores_gatillo = {}
        
        for kpi in kpis_filtrados:
            obj_guardado, real_guardado, gatillo_guardado = valores_por_kpi.get(kpi['id'], ({}, {}, {}))
            obj_por_periodo = {}
            real_por_periodo = {}
            gatillo_por_periodo = {}
            
            es_tiempo = (kpi.get('unidad') == 'HH:MM:SS')
            
            if tipo_reunion == 'diaria':
                for p in periodos_json:
                    fecha_key = p['fecha_inicio'].split('T')[0] 
                    v_obj = obj_guardado.get(fecha_key, '')
                    v_real = real_guardado.get(fecha_key, '')
                    v_gat = gatillo_guardado.get(fecha_key, '')
                    
                    obj_por_periodo[fecha_key] = segundos_a_tiempo(tiempo_a_segundos(v_obj)) if es_tiempo and v_obj != '' else v_obj
                    real_por_periodo[fecha_key] = segundos_a_tiempo(tiempo_a_segundos(v_real)) if es_tiempo and v_real != '' else v_real
                    gatillo_por_periodo[fecha_key] = segundos_a_tiempo(tiempo_a_segundos(v_gat)) if es_tiempo and v_gat != '' else v_gat
            else:
                for p in periodos_json:
                    try:
                        obj_calc, real_calc, gatillo_calc = agregar_valores_periodo(
                            kpi, p, obj_guardado, real_guardado, gatillo_guardado
                        )
                    except Exception as e:
                        import traceback
                        traceback.print_exc()
                        obj_calc = real_calc = gatillo_calc = None
                    
                    fecha_key = p['fecha_inicio'].split('T')[0]
                    
                    obj_por_periodo[fecha_key] = segundos_a_tiempo(obj_calc) if es_tiempo and obj_calc is not None else (obj_calc if obj_calc is not None else '')
                    real_por_periodo[fecha_key] = segundos_a_tiempo(real_calc) if es_tiempo and real_calc is not None else (real_calc if real_calc is not None else '')
                    gatillo_por_periodo[fecha_key] = segundos_a_tiempo(gatillo_calc) if es_tiempo and gatillo_calc is not None else (gatillo_calc if gatillo_calc is not None else '')
            
            valores_obj[kpi['id']] = obj_por_periodo
            valores_real[kpi['id']] = real_por_periodo
            valores_gatillo[kpi['id']] = gatillo_por_periodo
        
        return jsonify({
            'periodos': periodos_json,
            'elementos': elementos_filtrados,
            'valoresObj': valores_obj,
            'valoresReal': valores_real,
            'valoresGatillo': valores_gatillo,
            'mesesUnicos': meses_unicos,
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
                
        kpi_id = int(data['kpi_id'])
        set_valor(kpi_id, data['fecha'], data['tipo'], valor)
        return jsonify({'ok': True})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

# El resto de las rutas de app.py (elementos, acciones, comentarios, excel) quedan exactamente igual que en tu archivo original.
@app.route('/api/elementos', methods=['GET'])
def api_list_elementos():
    return jsonify(get_elementos_ordenados())

@app.route('/api/elemento/<int:elemento_id>', methods=['GET'])
def api_get_elemento(elemento_id):
    return jsonify(obtener_elemento_por_id(elemento_id))

@app.route('/api/elemento', methods=['POST'])
def api_create_elemento():
    try:
        return jsonify({'id': agregar_elemento(request.json)})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

@app.route('/api/elemento/<int:elemento_id>', methods=['PUT'])
def api_update_elemento(elemento_id):
    try:
        actualizar_elemento(elemento_id, request.json)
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
    if data.get('after_id'):
        insertar_separador_despues_de(data['after_id'], data.get('titulo', '---'))
    else:
        agregar_elemento({'tipo': 'separador', 'descripcion': data.get('titulo', '---'), 'codigo': None, 'duenio': '', 'unidad': '', 'calculo': '', 'polaridad': '', 'definicion': '', 'objetivo': '', 'forma_calculo': '', 'excluye': '', 'periodicidad': '', 'fuente_info': '', 'es_critico': 'no'})
    return jsonify({'ok': True})

@app.route('/api/reordenar', methods=['POST'])
def api_reordenar():
    reordenar_elementos(request.json.get('ordenes', []))
    return jsonify({'ok': True})

@app.route('/api/elemento/<int:kpi_id>/periodos', methods=['GET'])
def api_get_periodos(kpi_id): return jsonify(get_periodos_activos(kpi_id))

@app.route('/api/elemento/<int:kpi_id>/periodos', methods=['POST'])
def api_agregar_periodo(kpi_id):
    return jsonify({'id': agregar_periodo_activo(kpi_id, request.json['fecha_inicio'], request.json['fecha_fin'])})

@app.route('/api/periodo/<int:periodo_id>', methods=['DELETE'])
def api_eliminar_periodo(periodo_id):
    eliminar_periodo_activo(periodo_id)
    return jsonify({'ok': True})

@app.route('/api/comentario', methods=['POST'])
def guardar_comentario_route():
    guardar_comentario(request.json['kpi_id'], request.json['fecha'], request.json['tipo'], request.json.get('comentario', ''), request.json.get('plan_accion', ''))
    return jsonify({'ok': True})

@app.route('/api/comentario/<int:kpi_id>/<fecha>/<tipo>', methods=['GET'])
def obtener_comentario_route(kpi_id, fecha, tipo): return jsonify(obtener_comentario(kpi_id, fecha, tipo))

@app.route('/api/acciones', methods=['GET'])
def listar_acciones(): return jsonify(get_acciones())

@app.route('/api/accion', methods=['POST'])
def crear_accion_route():
    return jsonify({'id': crear_accion(request.json)})

@app.route('/api/accion/<int:accion_id>', methods=['PUT'])
def actualizar_accion_route(accion_id):
    actualizar_accion(accion_id, request.json)
    return jsonify({'ok': True})

@app.route('/api/accion/<int:accion_id>', methods=['DELETE'])
def eliminar_accion_route(accion_id):
    eliminar_accion(accion_id)
    return jsonify({'ok': True})

@app.route('/api/opciones_menu', methods=['GET'])
def get_opciones_menu_route(): return jsonify(get_opciones_menu())

@app.route('/api/opcion_menu', methods=['POST'])
def agregar_opcion_menu_route():
    agregar_opcion_menu(request.json['categoria'], request.json['valor'])
    return jsonify({'ok': True})

def estilo_excel(wb, ws, titulo=None):
    try:
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="2C3E50", end_color="2C3E50", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_border = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))
        if ws.max_row > 0 and ws.max_column > 0:
            for col in range(1, ws.max_column + 1):
                cell = ws.cell(row=1, column=col)
                cell.font, cell.fill, cell.alignment, cell.border = header_font, header_fill, header_alignment, thin_border
        for row in range(1, ws.max_row + 1):
            for col in range(1, ws.max_column + 1):
                cell = ws.cell(row=row, column=col)
                if not cell.border: cell.border = thin_border
                if row > 1: cell.alignment = Alignment(horizontal="center", vertical="center")
        for col in range(1, ws.max_column + 1):
            max_length = max([len(str(ws.cell(row=row, column=col).value or '')) for row in range(1, ws.max_row + 1)])
            ws.column_dimensions[openpyxl.utils.get_column_letter(col)].width = min(max_length + 2, 40)
        if titulo and ws.max_row > 0:
            ws.insert_rows(0)
            ws.cell(row=1, column=1, value=titulo)
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ws.max_column)
            title_cell = ws.cell(row=1, column=1)
            title_cell.font, title_cell.alignment = Font(bold=True, size=14), Alignment(horizontal="center", vertical="center")
            title_cell.fill = PatternFill(start_color="ECF0F1", end_color="ECF0F1", fill_type="solid")
    except Exception as e: print(f"Error estilos: {e}")

@app.route('/api/exportar/maestro', methods=['GET'])
def exportar_maestro():
    try:
        elementos = get_elementos_ordenados()
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Maestro KPI"
        headers = ['id', 'tipo', 'codigo', 'descripcion', 'duenio', 'unidad', 'calculo', 'polaridad', 'definicion', 'objetivo', 'forma_calculo', 'excluye', 'periodicidad', 'fuente_info', 'es_critico', 'orden']
        ws.append(headers)
        for elem in elementos:
            ws.append([elem.get(h, '') for h in headers])
        estilo_excel(wb, ws, "MAESTRO DE KPI - Exportación")
        output = io.BytesIO(); wb.save(output); output.seek(0)
        return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='maestro_kpi.xlsx')
    except Exception as e: return jsonify({'error': str(e)}), 500

@app.route('/api/exportar/valores', methods=['GET'])
def exportar_valores():
    try:
        kpis = get_elementos_ordenados()
        wb = openpyxl.Workbook(); ws_flat = wb.active; ws_flat.title = "Valores"
        ws_flat.append(['kpi_id', 'codigo', 'descripcion', 'fecha', 'tipo', 'valor'])
        ws_summary = wb.create_sheet("Resumen por KPI")
        ws_summary.append(['Código', 'Descripción', 'Dueño', 'Unidad', 'Cálculo', 'Polaridad', 'Total Obj', 'Total Real', 'Total Gatillo'])
        total_importados = 0
        for kpi in [k for k in kpis if k['tipo'] == 'kpi']:
            obj_data, real_data, gatillo_data = get_valores_completos(kpi['id'])
            for f, v in obj_data.items():
                if v is not None and v != '': ws_flat.append([kpi['id'], kpi.get('codigo', ''), kpi.get('descripcion', ''), f, 'obj', float(v) if v else '']); total_importados += 1
            for f, v in real_data.items():
                if v is not None and v != '': ws_flat.append([kpi['id'], kpi.get('codigo', ''), kpi.get('descripcion', ''), f, 'real', float(v) if v else '']); total_importados += 1
            for f, v in gatillo_data.items():
                if v is not None and v != '': ws_flat.append([kpi['id'], kpi.get('codigo', ''), kpi.get('descripcion', ''), f, 'gatillo', float(v) if v else '']); total_importados += 1
            ws_summary.append([kpi.get('codigo', ''), kpi.get('descripcion', ''), kpi.get('duenio', ''), kpi.get('unidad', ''), kpi.get('calculo', ''), kpi.get('polaridad', ''), sum([float(v) for v in obj_data.values() if v]), sum([float(v) for v in real_data.values() if v]), sum([float(v) for v in gatillo_data.values() if v])])
        estilo_excel(wb, ws_flat, f"VALORES - Total: {total_importados} registros"); estilo_excel(wb, ws_summary, "RESUMEN POR KPI")
        output = io.BytesIO(); wb.save(output); output.seek(0)
        return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='valores_kpi.xlsx')
    except Exception as e: return jsonify({'error': str(e)}), 500

@app.route('/api/importar/maestro', methods=['POST'])
def importar_maestro():
    if 'file' not in request.files or request.files['file'].filename == '': return jsonify({'error': 'Archivo no válido'}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(request.files['file'].read())); ws = wb.active
        elementos_importados, errores = [], []
        codigos_existentes = [e['codigo'] for e in get_elementos_ordenados() if e['tipo'] == 'kpi' and e['codigo']]
        for row_num, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or all(cell is None for cell in row): continue
            try:
                elem_data = dict(zip(['id', 'tipo', 'codigo', 'descripcion', 'duenio', 'unidad', 'calculo', 'polaridad', 'definicion', 'objetivo', 'forma_calculo', 'excluye', 'periodicidad', 'fuente_info', 'es_critico', 'orden'], [str(r).strip() if r else '' for r in row]))
                if elem_data['tipo'] == 'kpi':
                    if not elem_data['codigo'] or elem_data['codigo'] in codigos_existentes: errores.append(f"Fila {row_num}: Código vacío o duplicado"); continue
                    codigos_existentes.append(elem_data['codigo'])
                elementos_importados.append(agregar_elemento(elem_data))
            except Exception as e: errores.append(f"Fila {row_num}: {str(e)}")
        return jsonify({'ok': True, 'importados': len(elementos_importados), 'errores': errores})
    except Exception as e: return jsonify({'error': str(e)}), 400

@app.route('/api/importar/valores', methods=['POST'])
def importar_valores():
    if 'file' not in request.files or request.files['file'].filename == '': return jsonify({'error': 'Archivo no válido'}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(request.files['file'].read())); ws = wb.active
        codigo_to_id = {e['codigo']: e['id'] for e in get_elementos_ordenados() if e['tipo'] == 'kpi' and e['codigo']}
        valores_importados, errores = 0, []
        for row_num, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if not row or all(cell is None for cell in row): continue
            try:
                codigo, fecha, tipo, valor_str = str(row[1] or '').strip(), str(row[3] or '').strip(), str(row[4] or '').strip().lower(), str(row[5] or '').strip()
                if codigo not in codigo_to_id or not fecha or tipo not in ['obj', 'real', 'gatillo']: continue
                valor = (tiempo_a_segundos(valor_str) / 3600.0) if ':' in valor_str else (float(valor_str) if valor_str else None)
                if valor is not None: set_valor(codigo_to_id[codigo], fecha, tipo, valor); valores_importados += 1
            except Exception as e: errores.append(f"Fila {row_num}: {str(e)}")
        return jsonify({'ok': True, 'importados': valores_importados, 'errores': errores})
    except Exception as e: return jsonify({'error': str(e)}), 400

@app.route('/api/plantilla/maestro', methods=['GET'])
def plantilla_maestro():
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Plantilla Maestro KPI"
    ws.append(['id', 'tipo', 'codigo', 'descripcion', 'duenio', 'unidad', 'calculo', 'polaridad', 'definicion', 'objetivo', 'forma_calculo', 'excluye', 'periodicidad', 'fuente_info', 'es_critico', 'orden'])
    ws.append(['', 'kpi', '1.1', 'Lesiones', 'Ref Seguridad', '#', 'suma', '▼', 'Número de lesiones', 'Reducir a 0', 'Suma', 'Ninguna', 'diaria', 'Registro', 'no', ''])
    estilo_excel(wb, ws, "PLANTILLA MAESTRO KPI")
    output = io.BytesIO(); wb.save(output); output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='plantilla_maestro.xlsx')

@app.route('/api/plantilla/valores', methods=['GET'])
def plantilla_valores():
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Plantilla Valores"
    ws.append(['kpi_id', 'codigo', 'descripcion', 'fecha', 'tipo', 'valor'])
    ws.append(['', '1.1', 'Lesiones', '2026-01-01', 'obj', '0'])
    estilo_excel(wb, ws, "PLANTILLA VALORES KPI")
    output = io.BytesIO(); wb.save(output); output.seek(0)
    return send_file(output, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', as_attachment=True, download_name='plantilla_valores.xlsx')

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(debug=True, host='0.0.0.0', port=port)
