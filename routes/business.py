def extract_item_name(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return item.get('descripcion') or item.get('description') or item.get('factor') or item.get('name') or str(item)
    return str(item)

import os
import re
from flask import Blueprint, jsonify, request
from utils.db import supabase, db_execute, resolve_inst_id
from routes.ai import call_ai
import json

business_bp = Blueprint('business', __name__)

@business_bp.route('/api/business/matrix/<matrix_type>', methods=['GET'])
def get_matrix(matrix_type):
    try:
        inst_id = request.args.get('inst_id')
        if not inst_id:
            return jsonify({'error': 'inst_id is required'}), 400

        base_key = matrix_type.upper()
        scoped_key = f"{base_key}_{inst_id}"

        # 1. Buscar primero clave particionada por institución (evita colisión UNIQUE en table_id)
        res = db_execute(
            lambda: supabase.table('statistics').select('data_json').eq('table_id', scoped_key).order('id', desc=True).limit(1).execute(),
            retries=3,
            label=f"get_matrix_{scoped_key}"
        )
        # 2. Fallback a clave legacy filtrada por inst_id
        if not res.data:
            res = db_execute(
                lambda: supabase.table('statistics').select('data_json').eq('inst_id', inst_id).eq('table_id', base_key).order('id', desc=True).limit(1).execute(),
                retries=3,
                label=f"get_matrix_{base_key}"
            )
        if res.data:
            val = res.data[0]['data_json']
            if isinstance(val, str):
                try:
                    val = json.loads(val)
                except Exception:
                    pass
            return jsonify({'data': val})
        else:
            return jsonify({'data': {}})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@business_bp.route('/api/business/matrix/<matrix_type>', methods=['POST'])
def save_matrix(matrix_type):
    try:
        payload = request.json
        inst_id = payload.get('inst_id')
        data = payload.get('data') or {}
        results = payload.get('results', {})
        
        # Combinar results dentro de data si existen para que statistics los guarde todo
        if results:
            data['analysis_results'] = results

        base_key = matrix_type.upper()
        scoped_key = f"{base_key}_{inst_id}" if inst_id else base_key

        # 1. Buscar si ya existe fila legacy para ESTA misma institución o fila scoped
        res_scoped = db_execute(
            lambda: supabase.table('statistics').select("id").eq("table_id", scoped_key).order("id", desc=True).limit(1).execute(),
            retries=3,
            label=f"check_matrix_{scoped_key}"
        )
        if res_scoped.data:
            db_id = res_scoped.data[0]['id']
            db_execute(
                lambda: supabase.table('statistics').update({'data_json': data, 'inst_id': inst_id}).eq("id", db_id).execute(),
                retries=3,
                label=f"update_matrix_{scoped_key}"
            )
            return jsonify({'status': 'success', 'message': 'Matrix updated in statistics'})

        res_legacy = db_execute(
            lambda: supabase.table('statistics').select("id").eq("table_id", base_key).eq("inst_id", inst_id).order("id", desc=True).limit(1).execute(),
            retries=3,
            label=f"check_matrix_legacy_{base_key}"
        )
        if res_legacy.data:
            db_id = res_legacy.data[0]['id']
            db_execute(
                lambda: supabase.table('statistics').update({'data_json': data}).eq("id", db_id).execute(),
                retries=3,
                label=f"update_matrix_legacy_{base_key}"
            )
            return jsonify({'status': 'success', 'message': 'Matrix updated in statistics'})

        # 2. Insertar con clave única por institución (scoped_key) para evitar error 23505 statistics_table_id_key
        db_execute(
            lambda: supabase.table('statistics').insert({
                'inst_id': inst_id,
                'table_id': scoped_key,
                'program_id': None,
                'data_json': data
            }).execute(),
            retries=3,
            label=f"insert_matrix_{scoped_key}"
        )

        return jsonify({'status': 'success', 'message': 'Matrix inserted in statistics'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@business_bp.route('/api/business/ai_dofa', methods=['POST'])
def generate_ai_dofa():
    try:
        payload = request.json
        inst_id = payload.get('inst_id')
        
        if not inst_id:
            return jsonify({'error': 'inst_id is required'}), 400
            
        # Fetch MEFI and MEFE
        mefi_res = supabase.table('business_matrices').select('data_json').eq('inst_id', inst_id).eq('matrix_type', 'MEFI').execute()
        mefe_res = supabase.table('business_matrices').select('data_json').eq('inst_id', inst_id).eq('matrix_type', 'MEFE').execute()
        
        if not mefi_res.data or not mefe_res.data:
            return jsonify({'error': 'Las matrices MEFI y MEFE deben estar guardadas previamente.'}), 400
            
        mefi_data = mefi_res.data[0].get('data', {}).get('factors', [])
        mefe_data = mefe_res.data[0].get('data', {}).get('factors', [])
        
        fortalezas = [f"{f['factor']} (Peso: {f['weight']}, Calificación: {f['rating']})" for f in mefi_data if f['type'] == 'fortaleza']
        debilidades = [f"{f['factor']} (Peso: {f['weight']}, Calificación: {f['rating']})" for f in mefi_data if f['type'] == 'debilidad']
        oportunidades = [f"{f['factor']} (Peso: {f['weight']}, Calificación: {f['rating']})" for f in mefe_data if f['type'] == 'oportunidad']
        amenazas = [f"{f['factor']} (Peso: {f['weight']}, Calificación: {f['rating']})" for f in mefe_data if f['type'] == 'amenaza']
        
        system_prompt = "Eres un consultor estratégico experto (nivel McKinsey/BCG). Tu tarea es tomar matrices MEFI y MEFE empresariales y generar una Matriz DOFA Cruzada (TOWS) con estrategias accionables de alto impacto."
        user_prompt = f"""
Basado en los siguientes factores de la empresa:

FORTALEZAS:
{chr(10).join(fortalezas) if fortalezas else 'Ninguna registrada'}

DEBILIDADES:
{chr(10).join(debilidades) if debilidades else 'Ninguna registrada'}

OPORTUNIDADES:
{chr(10).join(oportunidades) if oportunidades else 'Ninguna registrada'}

AMENAZAS:
{chr(10).join(amenazas) if amenazas else 'Ninguna registrada'}

Por favor genera un reporte estructurado en Markdown que incluya:
1. Resumen Diagnóstico (1 párrafo)
2. Estrategias FO (Fortalezas + Oportunidades): Cómo usar fortalezas para aprovechar oportunidades.
3. Estrategias DO (Debilidades + Oportunidades): Cómo superar debilidades aprovechando oportunidades.
4. Estrategias FA (Fortalezas + Amenazas): Cómo usar fortalezas para evitar amenazas.
5. Estrategias DA (Debilidades + Amenazas): Tácticas defensivas.
6. Recomendación Estratégica Principal.

Usa un tono profesional, directivo y altamente estratégico.
"""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]
        
        ai_response = call_ai(messages, max_tokens=2000, inst_id=inst_id)
        
        return jsonify({'status': 'success', 'analysis': ai_response})
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@business_bp.route('/api/business/auto-populate-matrices', methods=['POST'])
def auto_populate_matrices():
    try:
        payload = request.json
        inst_id = payload.get('inst_id')
        program_id = payload.get('program_id', 0)
        
        if not inst_id:
            return jsonify({'error': 'inst_id is required'}), 400
            
        # 1. Fetch current Autoevaluacion data
        factors = supabase.table('factors').select("*, characteristics(id, name, weight)").eq("inst_id", inst_id).execute().data if not program_id or int(program_id) == 0 else supabase.table('factors').select("*, characteristics(id, name, weight)").eq("inst_id", inst_id).eq("program_id", program_id).execute().data
        evals = supabase.table('evaluations').select("char_id, rating").eq("inst_id", inst_id).execute().data if not program_id or int(program_id) == 0 else supabase.table('evaluations').select("char_id, rating").eq("inst_id", inst_id).eq("program_id", program_id).execute().data
        eval_map = {e['char_id']: e['rating'] for e in evals}
        
        if not factors:
            return jsonify({'error': 'No hay factores de autoevaluación registrados para analizar.'}), 404
            
        # 2. Build the MEFI matrix deterministically (Autoevaluacion is mostly Internal)
        # We will map them directly without using AI to save tokens.
        
        fortalezas = []
        debilidades = []
        
        # To calculate relative weights properly
        total_items = 0
        
        for f in factors:
            for c in f.get('characteristics', []):
                rating = eval_map.get(c['id'], 0)
                if rating > 0:
                    total_items += 1
                    
        if total_items == 0:
            return jsonify({'error': 'No hay características evaluadas aún.'}), 404
            
        base_weight = round(1.0 / total_items, 2)
        
        for f in factors:
            for c in f.get('characteristics', []):
                rating = eval_map.get(c['id'], 0)
                if rating > 0:
                    char_name = c.get('name', 'Desconocido')
                    # Scale 1-5 to 1-4 for matrix
                    # 5 -> 4, 4 -> 3, 3 -> 2, 1-2 -> 1
                    matrix_rating = 1
                    if rating >= 4.5:
                        matrix_rating = 4
                    elif rating >= 3.5:
                        matrix_rating = 3
                    elif rating >= 2.5:
                        matrix_rating = 2
                    else:
                        matrix_rating = 1
                        
                    item = {
                        "name": char_name,
                        "weight": base_weight,
                        "rating": matrix_rating
                    }
                    
                    if rating >= 3.5:
                        fortalezas.append(item)
                    else:
                        debilidades.append(item)
                        
        # 3. Return the JSON structure directly
        parsed_data = {
            "mefi": {
                "fortalezas": fortalezas,
                "debilidades": debilidades
            },
            "mefe": {
                "oportunidades": [],
                "amenazas": []
            }
        }
        
        return jsonify(parsed_data)
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@business_bp.route('/api/business/populate-from-dofa-pesta', methods=['POST'])
def populate_from_dofa_pesta():
    try:
        payload = request.json
        inst_id = payload.get('inst_id')
        program_id = payload.get('program_id', 0)
        
        if not inst_id:
            return jsonify({'error': 'inst_id is required'}), 400
            
        # 1. Fetch DOFA_INTERNAL
        dofa_int_res = supabase.table('statistics').select('data_json').eq('table_id', 'DOFA_INTERNAL').eq('inst_id', inst_id).order('id', desc=True).limit(1).execute()
        
        # 2. Fetch DOFA_EXTERNAL (PESTA)
        dofa_ext_res = supabase.table('statistics').select('data_json').eq('table_id', 'DOFA_EXTERNAL').eq('inst_id', inst_id).order('id', desc=True).limit(1).execute()
        
        if not dofa_int_res.data and not dofa_ext_res.data:
            return jsonify({'error': 'No se encontraron diagnósticos previos (DOFA o PESTA) para esta institución.'}), 404
            
        fortalezas = []
        debilidades = []
        oportunidades = []
        amenazas = []
        
        # Parse DOFA INTERNAL (Fortalezas y Debilidades)
        if dofa_int_res.data:
            dofa_data = dofa_int_res.data[0].get('data_json', {})
            if isinstance(dofa_data, str):
                dofa_data = json.loads(dofa_data)
                
            forts = dofa_data.get('fortalezas', [])
            debs = dofa_data.get('debilidades', [])
            
            # Asignar peso equitativo base
            total_int = len(forts) + len(debs)
            peso_int = round(1.0 / total_int, 2) if total_int > 0 else 0
            
            for item in forts:
                # Si item es un string o dict
                name = extract_item_name(item)
                fortalezas.append({"name": name, "weight": peso_int, "rating": 3}) # rating default 3 o 4 (fuerte)
                
            for item in debs:
                name = extract_item_name(item)
                debilidades.append({"name": name, "weight": peso_int, "rating": 2}) # rating default 1 o 2 (débil)
                
        # Parse DOFA EXTERNAL / PESTA (Oportunidades y Amenazas)
        if dofa_ext_res.data:
            pesta_data = dofa_ext_res.data[0].get('data_json', {})
            if isinstance(pesta_data, str):
                pesta_data = json.loads(pesta_data)
                
            opts = pesta_data.get('oportunidades', [])
            ams = pesta_data.get('amenazas', [])
            
            total_ext = len(opts) + len(ams)
            peso_ext = round(1.0 / total_ext, 2) if total_ext > 0 else 0
            
            for item in opts:
                name = item if isinstance(item, str) else item.get('description', item.get('factor', str(item)))
                oportunidades.append({"name": name, "weight": peso_ext, "rating": 3})
                
            for item in ams:
                name = item if isinstance(item, str) else item.get('description', item.get('factor', str(item)))
                amenazas.append({"name": name, "weight": peso_ext, "rating": 2})

        parsed_data = {
            "mefi": {
                "fortalezas": fortalezas,
                "debilidades": debilidades
            },
            "mefe": {
                "oportunidades": oportunidades,
                "amenazas": amenazas
            }
        }
        
        return jsonify(parsed_data)
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@business_bp.route('/api/business/ai_informe_gerencial', methods=['POST'])
def ai_informe_gerencial():
    try:
        data = request.json
        inst_id = data.get('inst_id')
        
        # Load all matrices
        def get_matrix(table_id):
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute('''
                SELECT data FROM statistics 
                WHERE inst_id = %s AND table_id = %s
                ORDER BY created_at DESC LIMIT 1
            ''', (inst_id, table_id))
            row = cursor.fetchone()
            cursor.close()
            conn.close()
            return row['data'] if row else None
            
        mefi = get_matrix('MEFI')
        mefe = get_matrix('MEFE')
        porter = get_matrix('PORTER')
        riesgos = get_matrix('RIESGOS')
        stakeholders = get_matrix('STAKEHOLDERS')
        
        # Compile prompt context
        context_parts = []
        
        if mefi and 'factors' in mefi:
            context_parts.append("FACTORES INTERNOS (MEFI):\n" + "\n".join([f"- {f.get('type')}: {f.get('factor')} (Ponderado: {float(f.get('weight', 0))*float(f.get('rating', 0))})" for f in mefi['factors']]))
            
        if mefe and 'factors' in mefe:
            context_parts.append("FACTORES EXTERNOS (MEFE):\n" + "\n".join([f"- {f.get('type')}: {f.get('factor')} (Ponderado: {float(f.get('weight', 0))*float(f.get('rating', 0))})" for f in mefe['factors']]))
            
        if porter and 'analysis' in porter and 'scores' in porter['analysis']:
            context_parts.append("ANALISIS COMPETITIVO (PORTER):\n" + "\n".join([f"- {s.get('force')}: Presión {s.get('score')}/10 - {s.get('description')}" for s in porter['analysis']['scores']]))
            
        if riesgos and 'risks' in riesgos:
            context_parts.append("RIESGOS ESTRATEGICOS:\n" + "\n".join([f"- {r.get('categoria')}: {r.get('descripcion')} (Impacto {r.get('impacto')}, Probabilidad {r.get('probabilidad')})" for r in riesgos['risks']]))
            
        if stakeholders and 'stakeholders' in stakeholders:
            context_parts.append("STAKEHOLDERS CLAVE:\n" + "\n".join([f"- {s.get('nombre')}: Poder {s.get('poder')}, Interés {s.get('interes')} - {s.get('estrategia')}" for s in stakeholders['stakeholders']]))
            
        if not context_parts:
            return jsonify({'status': 'error', 'error': 'No hay datos suficientes de las herramientas para generar el informe.'})
            
        full_context = "\n\n".join(context_parts)
        
        prompt = f'''
Actúa como un Consultor Estratégico Senior.
Analiza la siguiente información extraída de múltiples herramientas de diagnóstico de una organización:

{full_context}

Tu objetivo es generar el **Informe Gerencial de Evaluación Organizacional** consolidado.
Debe ser formal, directo y estar estructurado en formato Markdown.

Estructura obligatoria:
# 1. Resumen Ejecutivo Integrado
# 2. Diagnóstico del Entorno Competitivo y Riesgos
# 3. Alineación de Grupos de Interés (Stakeholders)
# 4. Estrategia Global Recomendada (Combinando todos los hallazgos)
'''
        
        # We assume get_gemini_response exists in business.py
        ai_response = get_gemini_response(prompt)
        
        return jsonify({'status': 'success', 'analysis': ai_response})
        
    except Exception as e:
        return jsonify({'status': 'error', 'error': str(e)}), 500



@business_bp.route('/api/business/ai_porter', methods=['POST'])
def ai_porter_analysis():
    try:
        payload = request.json
        forces = payload.get('forces', {})
        
        prompt = f'''
        Actúa como un experto en estrategia corporativa y Análisis de las 5 Fuerzas de Porter.
        Evalúa la siguiente industria/empresa según las descripciones proporcionadas para cada fuerza.
        Si alguna fuerza está vacía, asume un escenario estándar o deduce la presión basada en el contexto general.
        
        1. Rivalidad: {forces.get('rivalidad', '')}
        2. Proveedores: {forces.get('proveedores', '')}
        3. Clientes: {forces.get('clientes', '')}
        4. Entrantes: {forces.get('entrantes', '')}
        5. Sustitutos: {forces.get('sustitutos', '')}
        
        Debes devolver un análisis estructurado estrictamente en formato JSON con la siguiente estructura (y nada más que el JSON puro, sin backticks de markdown):
        {{
            "scores": {{
                "Rivalidad": <número 1-10>,
                "Poder Proveedores": <número 1-10>,
                "Poder Clientes": <número 1-10>,
                "Nuevos Entrantes": <número 1-10>,
                "Sustitutos": <número 1-10>
            }},
            "strategic_advice": "Una conclusión estratégica de máximo 3 párrafos sobre cómo la empresa debería posicionarse ante estas fuerzas."
        }}
        Recuerda: 10 significa máxima presión/amenaza, 1 significa mínima presión/amenaza.
        '''
        
        import google.generativeai as genai
        import json
        
        model = genai.GenerativeModel('gemini-1.5-flash')
        response = model.generate_content(prompt)
        text = response.text.replace('```json', '').replace('```', '').strip()
        result = json.loads(text)
        
        return jsonify({'status': 'success', 'analysis': result})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@business_bp.route('/api/business/iso9001_generate', methods=['POST'])
def generate_iso9001_ai():
    try:
        payload = request.json
        inst_id = payload.get('inst_id')
        action_type = payload.get('action_type', 'all') # 'all', 'policy', 'sipoc', 'act'
        process_name = payload.get('process_name', '')
        
        # 1. Fetch DOFA & Porter for strategic context
        dofa_res = supabase.table('statistics').select('data_json').eq('table_id', 'DOFA_MATRIX').eq('inst_id', inst_id).order('id', desc=True).limit(1).execute()
        porter_res = supabase.table('statistics').select('data_json').eq('table_id', 'PORTER').eq('inst_id', inst_id).order('id', desc=True).limit(1).execute()
        
        context_text = ""
        if dofa_res.data:
            context_text += "DOFA Context: " + str(dofa_res.data[0]['data_json']) + "\n"
        if porter_res.data:
            context_text += "Porter Context: " + str(porter_res.data[0]['data_json']) + "\n"
            
        import google.generativeai as genai
        import json
        model = genai.GenerativeModel('gemini-1.5-flash')
        
        if action_type == 'policy':
            prompt = f'''
            Actúa como Auditor Líder ISO 9001:2015.
            Basándote en el siguiente contexto estratégico organizacional:
            {context_text}
            
            Redacta:
            1. Una Política de Calidad formal, comprometiéndose con la satisfacción del cliente y la mejora continua.
            2. 4 Objetivos de Calidad medibles y alineados con la política.
            
            Responde ÚNICAMENTE en JSON estructurado (sin backticks de markdown):
            {{
                "politica": "Texto de la política...",
                "objetivos": ["Objetivo 1...", "Objetivo 2...", "Objetivo 3...", "Objetivo 4..."]
            }}
            '''
        elif action_type == 'act':
            prompt = f'''
            Actúa como Auditor Líder ISO 9001:2015.
            Evalúa el proceso '{process_name}' bajo el ciclo PHVA con los siguientes datos:
            {payload.get('process_data', {})}
            
            Genera un informe de evaluación de auditoría y propone 3 Acciones de Mejora Correctivas/Preventivas (ISO 9001 Cláusula 10).
            
            Responde ÚNICAMENTE en JSON estructurado (sin backticks):
            {{
                "evaluacion_auditor": "Diagnóstico de cumplimiento del proceso...",
                "acciones_mejora": [
                    {{"accion": "...", "causa_raiz": "...", "responsable": "...", "plazo": "..."}},
                    {{"accion": "...", "causa_raiz": "...", "responsable": "...", "plazo": "..."}}
                ]
            }}
            '''
        else:
            prompt = f'''
            Actúa como Auditor Líder ISO 9001:2015.
            Basándote en el contexto estratégico: {context_text}
            Genera la estructura de un Sistema de Gestión de Calidad ISO 9001:
            - Política de Calidad
            - 4 Objetivos de Calidad
            - Mapa de Procesos (Estratégicos, Misionales, Apoyo)
            
            Responde ÚNICAMENTE en JSON estructurado (sin backticks):
            {{
                "politica": "...",
                "objetivos": ["..."],
                "procesos": {{
                    "estrategicos": ["Gestión de la Dirección", "Aseguramiento de Calidad y Riesgos"],
                    "misionales": ["Gestión Académica y Docencia", "Investigación e Innovación", "Proyección Social y Extensión"],
                    "apoyo": ["Gestión del Talento Humano", "Tecnología y Sistemas (TI)", "Gestión Financiera", "Infraestructura"]
                }}
            }}
            '''
            
        response = model.generate_content(prompt)
        text = response.text.replace('```json', '').replace('```', '').strip()
        result = json.loads(text)
        return jsonify({'status': 'success', 'data': result})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500

@business_bp.route('/api/business/ai_expert_improve', methods=['POST'])
def ai_expert_improve():
    try:
        data = request.json
        original_text = data.get('text', '')
        
        prompt = f'''Eres un experto Doctor en Dirección Administrativa y Gerencia Estratégica.
Se te proporciona una sección de un Informe Gerencial Integral. Tu tarea es analizar, mejorar y elevar el tono de este texto a un nivel altamente profesional y ejecutivo, sin perder los datos originales.
Texto original:
{original_text}

Devuelve únicamente el texto mejorado en formato HTML (puedes usar <strong>, <ul>, <p>, etc.) o texto plano si prefieres, pero preferiblemente HTML limpio. No uses markdown.'''

        model = get_gemini_model()
        if not model:
            return jsonify({'status': 'error', 'error': 'AI not configured'}), 500
            
        response = model.generate_content(prompt)
        return jsonify({'status': 'success', 'improved_text': response.text})
    except Exception as e:
        print(f"Error in ai_expert_improve: {e}")
        return jsonify({'status': 'error', 'error': str(e)}), 500


# ==============================================================================
# BALANCED SCORECARD (CUADRO DE MANDO INTEGRAL - BSC) ARTICULADO CON SKEL
# ==============================================================================

def _parse_json_safe(val):
    if isinstance(val, (dict, list)):
        return val
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return {}
    return {}


@business_bp.route('/api/business/bsc/sync-skel', methods=['GET'])
def bsc_sync_skel():
    """Articula automáticamente toda la información disponible en SKEL para alimentar las 4 perspectivas del Balanced Scorecard."""
    try:
        inst_id = resolve_inst_id(request.args.get('inst_id'))
        inst_info = {"id": inst_id, "name": "Organización", "description": ""}
        try:
            ires = db_execute(
                lambda: supabase.table('institution').select('id, name, description, logo_url').eq('id', inst_id).limit(1).execute(),
                retries=2, label="bsc_sync_inst"
            )
            if ires.data:
                inst_info = ires.data[0]
        except Exception as e:
            print(f"[BSC Sync] institution warning: {e}")

        # 1. Consultar todas las matrices B2B en 1 sola petición a statistics (soporta clave legacy y clave por inst_id)
        matrix_keys = ['MEFI', 'MEFE', 'DOFA_INTERNAL', 'DOFA_EXTERNAL', 'PORTER', 'RIESGOS', 'STAKEHOLDERS', 'COMUNICACION', 'ISO9001']
        all_lookup_keys = matrix_keys + [f"{k}_{inst_id}" for k in matrix_keys]
        matrices = {}
        try:
            sres = db_execute(
                lambda: supabase.table('statistics').select('id, table_id, data_json').eq('inst_id', inst_id).in_('table_id', all_lookup_keys).order('id', desc=True).execute(),
                retries=2, label="bsc_sync_matrices"
            )
            for row in (sres.data or []):
                tid = str(row.get('table_id') or '').upper()
                base_tid = tid[:-len(f"_{inst_id}")] if tid.endswith(f"_{inst_id}") else tid
                if base_tid and base_tid not in matrices:
                    matrices[base_tid] = _parse_json_safe(row.get('data_json'))
        except Exception as e:
            print(f"[BSC Sync] matrices warning: {e}")

        sources = {}
        auto_kpis = []

        # --- A. Autoevaluación Institucional (Procesos Internos) ---
        autoeval_metrics = {"factors_count": 0, "evaluated_chars": 0, "avg_score_5": 0.0, "avg_pct": 0.0, "top_gaps": []}
        try:
            f_res = db_execute(lambda: supabase.table('factors').select('id, name, characteristics(id, name)').eq('inst_id', inst_id).execute(), retries=2, label="bsc_sync_factors")
            e_res = db_execute(lambda: supabase.table('evaluations').select('char_id, rating').eq('inst_id', inst_id).execute(), retries=2, label="bsc_sync_evals")
            factors = f_res.data or []
            eval_map = {e['char_id']: float(e['rating']) for e in (e_res.data or []) if e.get('rating') is not None}
            ratings = []
            gaps = []
            for f in factors:
                for c in (f.get('characteristics') or []):
                    r = eval_map.get(c['id'])
                    if r is not None and r > 0:
                        ratings.append(r)
                        if r < 3.5:
                            gaps.append({"name": c.get('name', ''), "rating": round(r, 2)})
            gaps.sort(key=lambda x: x['rating'])
            avg_5 = round(sum(ratings) / len(ratings), 2) if ratings else 0.0
            avg_pct = round((avg_5 / 5.0) * 100, 1) if ratings else 0.0
            autoeval_metrics = {
                "factors_count": len(factors),
                "evaluated_chars": len(ratings),
                "avg_score_5": avg_5,
                "avg_pct": avg_pct,
                "top_gaps": gaps[:5]
            }
            if ratings:
                auto_kpis.append({
                    "perspective": "procesos",
                    "objective": "Elevar el nivel de madurez y cumplimiento de procesos institucionales",
                    "kpi": "Índice Global de Autoevaluación SKEL",
                    "formula": "(Promedio Calificaciones Evaluadas / 5.0) x 100",
                    "baseline": avg_pct,
                    "current": avg_pct,
                    "target": 90.0,
                    "unit": "%",
                    "polarity": "higher",
                    "weight": 15,
                    "frequency": "Semestral",
                    "owner": "Dirección de Calidad",
                    "source": "SKEL · Autoevaluación",
                    "initiative": "Cerrar brechas en características con calificación < 3.5"
                })
        except Exception as e:
            print(f"[BSC Sync] autoeval warning: {e}")

        sources["autoevaluacion"] = {
            "label": "Autoevaluación SKEL",
            "perspective": "procesos",
            "connected": autoeval_metrics["evaluated_chars"] > 0,
            "summary": f"{autoeval_metrics['avg_pct']}% cumplimiento ({autoeval_metrics['evaluated_chars']} características evaluadas)" if autoeval_metrics["evaluated_chars"] > 0 else "Sin evaluaciones registradas",
            "metrics": autoeval_metrics
        }

        # --- B. Planificación Estratégica (Procesos / Financiera) ---
        plan_metrics = {"axes": 0, "strategies": 0, "activities": 0, "avg_progress": 0.0}
        try:
            ax = db_execute(lambda: supabase.table('planning_axes').select('id, name').eq('inst_id', inst_id).execute(), retries=2, label="bsc_sync_axes").data or []
            st = db_execute(lambda: supabase.table('planning_strategies').select('id, description, quadrant').eq('inst_id', inst_id).execute(), retries=2, label="bsc_sync_strats").data or []
            plan_metrics["axes"] = len(ax)
            plan_metrics["strategies"] = len(st)
            if st:
                st_ids = [s['id'] for s in st]
                go = db_execute(lambda: supabase.table('planning_general_objectives').select('id').in_('strategy_id', st_ids).execute(), retries=2, label="bsc_sync_go").data or []
                if go:
                    go_ids = [g['id'] for g in go]
                    so = db_execute(lambda: supabase.table('planning_specific_objectives').select('id').in_('general_objective_id', go_ids).execute(), retries=2, label="bsc_sync_so").data or []
                    if so:
                        so_ids = [s['id'] for s in so]
                        acts = db_execute(lambda: supabase.table('planning_activities').select('id, progress, status').in_('specific_objective_id', so_ids).execute(), retries=2, label="bsc_sync_acts").data or []
                        plan_metrics["activities"] = len(acts)
                        if acts:
                            progs = [float(a.get('progress') or 0) for a in acts]
                            plan_metrics["avg_progress"] = round(sum(progs) / len(progs), 1)
                            auto_kpis.append({
                                "perspective": "procesos",
                                "objective": "Garantizar la ejecución disciplinada del Plan de Mejoramiento",
                                "kpi": "Porcentaje de Ejecución del Plan Estratégico SKEL",
                                "formula": "Promedio de avance de actividades estratégicas (%)",
                                "baseline": plan_metrics["avg_progress"],
                                "current": plan_metrics["avg_progress"],
                                "target": 95.0,
                                "unit": "%",
                                "polarity": "higher",
                                "weight": 15,
                                "frequency": "Trimestral",
                                "owner": "Dirección de Planeación",
                                "source": "SKEL · Planificación",
                                "initiative": "Seguimiento quincenal a actividades críticas del plan"
                            })
        except Exception as e:
            print(f"[BSC Sync] planning warning: {e}")

        sources["planificacion"] = {
            "label": "Planificación Estratégica",
            "perspective": "procesos",
            "connected": plan_metrics["strategies"] > 0 or plan_metrics["activities"] > 0,
            "summary": f"{plan_metrics['strategies']} estrategias · {plan_metrics['activities']} actividades ({plan_metrics['avg_progress']}% avance)" if (plan_metrics["strategies"] or plan_metrics["activities"]) else "Sin plan cargado",
            "metrics": plan_metrics
        }

        # --- C. Matrices MEFI / MEFE / DOFA ---
        mefi = matrices.get('MEFI') or {}
        mefe = matrices.get('MEFE') or {}
        mefi_factors = mefi.get('factors') if isinstance(mefi, dict) else []
        mefe_factors = mefe.get('factors') if isinstance(mefe, dict) else []
        mefi_score = round(sum(float(f.get('weight', 0) or 0) * float(f.get('rating', 0) or 0) for f in (mefi_factors or []) if isinstance(f, dict)), 2)
        mefe_score = round(sum(float(f.get('weight', 0) or 0) * float(f.get('rating', 0) or 0) for f in (mefe_factors or []) if isinstance(f, dict)), 2)
        has_mefi_mefe = bool(mefi_factors or mefe_factors)
        sources["mefi_mefe"] = {
            "label": "Matrices MEFI / MEFE & DOFA",
            "perspective": "financiera",
            "connected": has_mefi_mefe,
            "summary": f"MEFI: {mefi_score}/4.0 · MEFE: {mefe_score}/4.0 ({len(mefi_factors or []) + len(mefe_factors or [])} factores)" if has_mefi_mefe else "Sin matrices MEFI/MEFE",
            "metrics": {"mefi_score": mefi_score, "mefe_score": mefe_score, "mefi_count": len(mefi_factors or []), "mefe_count": len(mefe_factors or [])}
        }

        # --- D. 5 Fuerzas de Porter (Clientes / Mercado) ---
        porter = matrices.get('PORTER') or {}
        porter_scores = []
        if isinstance(porter, dict):
            an = porter.get('analysis') or porter.get('analysis_results') or {}
            if isinstance(an, dict) and isinstance(an.get('scores'), dict):
                porter_scores = [{"force": k, "score": v} for k, v in an['scores'].items()]
            elif isinstance(an, dict) and isinstance(an.get('scores'), list):
                porter_scores = an['scores']
        avg_porter = round(sum(float(x.get('score', 0) or 0) for x in porter_scores) / len(porter_scores), 1) if porter_scores else 0.0
        sources["porter"] = {
            "label": "5 Fuerzas de Porter",
            "perspective": "clientes",
            "connected": len(porter_scores) > 0,
            "summary": f"Presión competitiva media: {avg_porter}/10" if porter_scores else "Sin análisis de Porter",
            "metrics": {"avg_pressure": avg_porter, "forces": porter_scores}
        }

        # --- E. Gestión de Riesgos (Procesos Internos) ---
        riesgos = matrices.get('RIESGOS') or {}
        risks_list = riesgos.get('risks') if isinstance(riesgos, dict) else (riesgos if isinstance(riesgos, list) else [])
        risks_list = risks_list or []
        high_risks = [r for r in risks_list if isinstance(r, dict) and (float(r.get('impacto', 0) or 0) * float(r.get('probabilidad', 0) or 0) >= 12 or str(r.get('nivel', '')).lower() in ('alto', 'critico', 'crítico', 'extremo'))]
        sources["riesgos"] = {
            "label": "Gestión de Riesgos",
            "perspective": "procesos",
            "connected": len(risks_list) > 0,
            "summary": f"{len(risks_list)} riesgos identificados ({len(high_risks)} críticos/altos)" if risks_list else "Sin matriz de riesgos",
            "metrics": {"total": len(risks_list), "high": len(high_risks)}
        }
        if risks_list:
            mitig_pct = round(((len(risks_list) - len(high_risks)) / len(risks_list)) * 100, 1)
            auto_kpis.append({
                "perspective": "procesos",
                "objective": "Mitigar riesgos estratégicos y operativos de alto impacto",
                "kpi": "Porcentaje de Riesgos Bajo Control / No Críticos",
                "formula": "((Total Riesgos - Riesgos Críticos) / Total Riesgos) x 100",
                "baseline": mitig_pct,
                "current": mitig_pct,
                "target": 90.0,
                "unit": "%",
                "polarity": "higher",
                "weight": 10,
                "frequency": "Trimestral",
                "owner": "Oficina de Control y Riesgos",
                "source": "SKEL · Gestión de Riesgos",
                "initiative": "Ejecutar controles preventivos sobre los riesgos de mayor severidad"
            })

        # --- F. Stakeholders y Matriz de Comunicación (Clientes) ---
        st_data = matrices.get('STAKEHOLDERS') or {}
        st_list = st_data.get('stakeholders') if isinstance(st_data, dict) else (st_data if isinstance(st_data, list) else [])
        st_list = st_list or []
        com_data = matrices.get('COMUNICACION') or {}
        com_list = com_data.get('items') or com_data.get('communications') or (com_data if isinstance(com_data, list) else [])
        com_list = com_list or []
        sources["stakeholders_com"] = {
            "label": "Stakeholders y Comunicación",
            "perspective": "clientes",
            "connected": len(st_list) > 0 or len(com_list) > 0,
            "summary": f"{len(st_list)} grupos de interés · {len(com_list)} acciones de comunicación" if (st_list or com_list) else "Sin mapeo de stakeholders/comunicación",
            "metrics": {"stakeholders_count": len(st_list), "communications_count": len(com_list)}
        }

        # --- G. ISO 9001:2015 SGC (Procesos Internos) ---
        iso_data = matrices.get('ISO9001') or {}
        iso_procs = iso_data.get('processes') or {} if isinstance(iso_data, dict) else {}
        iso_ncs = iso_data.get('non_conformities') or iso_data.get('ncs') or [] if isinstance(iso_data, dict) else []
        iso_objs = iso_data.get('objetivos') or iso_data.get('objectives') or [] if isinstance(iso_data, dict) else []
        iso_has = bool(iso_procs or iso_ncs or iso_objs or (isinstance(iso_data, dict) and iso_data.get('politica')))
        closed_ncs = [nc for nc in iso_ncs if isinstance(nc, dict) and str(nc.get('estado', '')).lower() in ('cerrada', 'resuelta', 'completada', 'eficaz')]
        nc_close_pct = round((len(closed_ncs) / len(iso_ncs)) * 100, 1) if iso_ncs else 100.0
        sources["iso9001"] = {
            "label": "SGC ISO 9001:2015",
            "perspective": "procesos",
            "connected": iso_has,
            "summary": f"{len(iso_procs)} procesos caracterizados · {len(iso_ncs)} NC ({nc_close_pct}% cerradas)" if iso_has else "Sin datos de ISO 9001:2015",
            "metrics": {"processes_count": len(iso_procs), "ncs_total": len(iso_ncs), "ncs_closed_pct": nc_close_pct, "objectives_count": len(iso_objs)}
        }
        if iso_ncs:
            auto_kpis.append({
                "perspective": "procesos",
                "objective": "Asegurar la eficacia y mejora continua del Sistema de Gestión de Calidad ISO 9001",
                "kpi": "Tasa de Cierre Eficaz de No Conformidades (ISO 9001)",
                "formula": "(No Conformidades Cerradas / Total No Conformidades) x 100",
                "baseline": nc_close_pct,
                "current": nc_close_pct,
                "target": 95.0,
                "unit": "%",
                "polarity": "higher",
                "weight": 10,
                "frequency": "Trimestral",
                "owner": "Líder SGC ISO 9001",
                "source": "SKEL · ISO 9001:2015",
                "initiative": "Plan de cierre de acciones correctivas cláusula 10"
            })

        # --- H. SKEL HC 360 (Aprendizaje y Crecimiento / Capital Humano) ---
        hc_metrics = {"empresas": 0, "colaboradores": 0, "evaluaciones": 0, "completadas": 0, "cobertura_pct": 0.0}
        try:
            emp_res = db_execute(lambda: supabase.table('skel_empresas').select('id, nombre').execute(), retries=2, label="bsc_sync_hc_emp").data or []
            col_res = db_execute(lambda: supabase.table('skel_colaboradores').select('id, empresa_id').execute(), retries=2, label="bsc_sync_hc_col").data or []
            ev_res = db_execute(lambda: supabase.table('skel_evaluaciones').select('id, estado').execute(), retries=2, label="bsc_sync_hc_ev").data or []
            hc_metrics["empresas"] = len(emp_res)
            hc_metrics["colaboradores"] = len(col_res)
            hc_metrics["evaluaciones"] = len(ev_res)
            hc_metrics["completadas"] = sum(1 for e in ev_res if str(e.get('estado') or '').lower() in ('completada', 'finalizada', 'cerrada', 'completed'))
            hc_metrics["cobertura_pct"] = round((hc_metrics["completadas"] / hc_metrics["evaluaciones"]) * 100, 1) if hc_metrics["evaluaciones"] > 0 else 0.0
            if hc_metrics["colaboradores"] > 0:
                auto_kpis.append({
                    "perspective": "aprendizaje",
                    "objective": "Fortalecer competencias y desarrollo del capital humano (SKEL HC 360)",
                    "kpi": "Cobertura de Evaluaciones de Competencias 360° Completadas",
                    "formula": "(Evaluaciones 360 Completadas / Evaluaciones Programadas) x 100",
                    "baseline": hc_metrics["cobertura_pct"],
                    "current": hc_metrics["cobertura_pct"],
                    "target": 95.0,
                    "unit": "%",
                    "polarity": "higher",
                    "weight": 15,
                    "frequency": "Semestral",
                    "owner": "Gestión del Talento Humano",
                    "source": "SKEL · HC 360",
                    "initiative": "Desplegar planes individuales de cierre de brechas y formación 360°"
                })
        except Exception as e:
            print(f"[BSC Sync] SKEL HC 360 warning: {e}")

        sources["skel_hc360"] = {
            "label": "SKEL HC 360 (Talento Humano)",
            "perspective": "aprendizaje",
            "connected": hc_metrics["colaboradores"] > 0 or hc_metrics["evaluaciones"] > 0,
            "summary": f"{hc_metrics['colaboradores']} colaboradores · {hc_metrics['evaluaciones']} evaluaciones 360° ({hc_metrics['cobertura_pct']}% completadas)" if (hc_metrics["colaboradores"] or hc_metrics["evaluaciones"]) else "Sin registros en SKEL HC 360",
            "metrics": hc_metrics
        }

        connected_count = sum(1 for s in sources.values() if s["connected"])
        skel_coverage_pct = round((connected_count / len(sources)) * 100) if sources else 0

        return jsonify({
            "status": "success",
            "institution": inst_info,
            "sources": sources,
            "auto_kpis": auto_kpis,
            "connected_count": connected_count,
            "total_sources": len(sources),
            "skel_coverage_pct": skel_coverage_pct
        })
    except Exception as e:
        print(f"[BSC Sync Error] {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@business_bp.route('/api/business/bsc/ai-suggest-kpis', methods=['POST'])
def bsc_ai_suggest_kpis():
    """Genera una batería óptima de objetivos estratégicos y KPIs para las 4 perspectivas del BSC cruzando SKEL + perfil del usuario."""
    try:
        payload = request.json or {}
        inst_id = resolve_inst_id(payload.get('inst_id'))
        profile = payload.get('profile') or {}
        baselines = payload.get('baselines') or {}
        skel_summary = payload.get('skel_summary') or {}

        system_prompt = (
            "Eres un Consultor Senior de Estrategia Corporativa certificado en Balanced Scorecard (Metodología Kaplan & Norton) "
            "con experiencia nivel McKinsey/BCG. Diseñas Cuadros de Mando Integrales precisos, cuantificables, con relaciones causa-efecto claras "
            "y totalmente alineados con la realidad financiera, de mercado, operativa y de talento humano de la organización."
        )
        user_prompt = f"""Diseña un Balanced Scorecard (Cuadro de Mando Integral) óptimo para la siguiente organización:

PERFIL ESTRATÉGICO SUMINISTRADO POR EL USUARIO:
{json.dumps(profile, ensure_ascii=False, indent=2)}

LÍNEA BASE COMPLEMENTARIA POR PERSPECTIVA:
{json.dumps(baselines, ensure_ascii=False, indent=2)}

DATOS ARTICULADOS DESDE LOS MÓDULOS DE SKEL:
{json.dumps(skel_summary, ensure_ascii=False, indent=2)}

Genera exactamente 12 indicadores clave (3 por cada una de las 4 perspectivas: "financiera", "clientes", "procesos", "aprendizaje") que sean 100% medibles, realistas y coherentes con los datos suministrados.
Responde ÚNICAMENTE con un JSON válido (sin markdown ni texto adicional) con esta estructura exacta:
{{
  "kpis": [
    {{
      "perspective": "financiera",
      "objective": "Objetivo estratégico concreto",
      "kpi": "Nombre del KPI",
      "formula": "Fórmula exacta de cálculo",
      "baseline": 10.0,
      "current": 12.0,
      "target": 18.0,
      "unit": "%",
      "polarity": "higher",
      "weight": 10,
      "frequency": "Trimestral",
      "owner": "Dirección Financiera",
      "source": "Manual / ERP / SKEL",
      "initiative": "Iniciativa estratégica concreta para alcanzar la meta"
    }}
  ]
}}
Usa polarity="higher" cuando un valor más alto es mejor, o polarity="lower" cuando un valor más bajo es mejor (ej: costos, rotación, defectos, tiempo de ciclo).
Asegúrate de que los pesos (weight) sumen aproximadamente 100 en total."""

        raw = call_ai(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            max_tokens=4000,
            temperature=0.3,
            inst_id=inst_id
        )
        cleaned = re.sub(r'^```(?:json)?\s*', '', (raw or '').strip(), flags=re.IGNORECASE)
        cleaned = re.sub(r'\s*```$', '', cleaned).strip()
        m = re.search(r'\{[\s\S]*\}', cleaned)
        parsed = json.loads(m.group(0) if m else cleaned)
        return jsonify({"status": "success", "kpis": parsed.get("kpis") or []})
    except Exception as e:
        print(f"[BSC AI Suggest Error] {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@business_bp.route('/api/business/bsc/ai-analyze', methods=['POST'])
def bsc_ai_analyze():
    """Genera un Análisis Estratégico Integral 360° del Balanced Scorecard cruzando SKEL + datos complementarios + semáforo de KPIs."""
    try:
        payload = request.json or {}
        inst_id = resolve_inst_id(payload.get('inst_id'))
        bsc_data = payload.get('bsc_data') or {}
        skel_summary = payload.get('skel_summary') or {}
        scorecard_stats = payload.get('scorecard_stats') or {}

        system_prompt = (
            "Eres un Director de Estrategia y Consultor Senior en Balanced Scorecard (Kaplan & Norton) y Gobierno Corporativo. "
            "Emitirás un Dictamen Estratégico Ejecutivo en español, en formato Markdown formal, basado exclusivamente en la evidencia cuantitativa "
            "de los indicadores del Balanced Scorecard, los datos financieros/comerciales/operativos/talento ingresados y la información articulada de SKEL."
        )
        user_prompt = f"""Analiza en profundidad el siguiente Balanced Scorecard (Cuadro de Mando Integral):

RESUMEN CUANTITATIVO DEL SEMÁFORO:
{json.dumps(scorecard_stats, ensure_ascii=False, indent=2)}

IDENTIDAD Y CONTEXTO ESTRATÉGICO:
{json.dumps(bsc_data.get('profile') or {}, ensure_ascii=False, indent=2)}

LÍNEA BASE COMPLEMENTARIA (FINANCIERA, CLIENTES, PROCESOS, APRENDIZAJE):
{json.dumps(bsc_data.get('baselines') or {}, ensure_ascii=False, indent=2)}

MATRIZ DE OBJETIVOS E INDICADORES (KPIs):
{json.dumps(bsc_data.get('kpis') or [], ensure_ascii=False, indent=2)[:18000]}

ARTICULACIÓN CON MÓDULOS DE SKEL (AUTOEVALUACIÓN, PLANIFICACIÓN, MEFI/MEFE, PORTER, RIESGOS, ISO 9001, STAKEHOLDERS, HC 360):
{json.dumps(skel_summary, ensure_ascii=False, indent=2)[:8000]}

Genera un **INFORME EJECUTIVO DE ANÁLISIS DEL BALANCED SCORECARD** en Markdown estructurado con exactamente estas secciones:
# 1. Diagnóstico Ejecutivo e Índice de Salud Estratégica
(Evalúa el desempeño global y el equilibrio entre las 4 perspectivas)
# 2. Evaluación Profunda por Perspectiva (Financiera, Clientes, Procesos Internos, Aprendizaje y Crecimiento)
(Identifica fortalezas, indicadores en rojo/amarillo y brechas críticas frente a metas)
# 3. Auditoría de la Cadena Causa–Efecto (Mapa Estratégico)
(Analiza si las iniciativas de Aprendizaje y Procesos realmente están apalancando los resultados de Clientes y Finanzas, y señala desconexiones)
# 4. Articulación con el Ecosistema SKEL (ISO 9001, Riesgos, Porter, DOFA, Planificación y HC 360)
(Cómo se cruzan los hallazgos del BSC con las herramientas ya levantadas en SKEL y qué datos faltantes conviene completar)
# 5. Plan de Choque y Hoja de Ruta Prioritaria (30 - 60 - 90 Días)
(Tabla Markdown con Acción Prioritaria, Perspectiva, Responsable Sugerido, Impacto Esperado y Plazo)
# 6. Recomendaciones Estratégicas para la Alta Dirección / Junta Directiva"""

        analysis_md = call_ai(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            max_tokens=8192,
            temperature=0.3,
            inst_id=inst_id
        )
        return jsonify({"status": "success", "analysis": analysis_md})
    except Exception as e:
        print(f"[BSC AI Analyze Error] {e}")
        return jsonify({"status": "error", "message": str(e)}), 500
