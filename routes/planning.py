from flask import Blueprint, jsonify, request, render_template
from utils.auth import require_permission

def safe_int(val, default=1):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default
from utils.db import supabase, get_active_inst_id, resolve_inst_id, db_execute
import traceback
import io
import os
import re

planning_bp = Blueprint('planning', __name__)
from routes.ai import call_ai

# --- MÓDULO PLANIFICACIÓN Y CONTROL ---

@planning_bp.route('/planificacion.html')
@planning_bp.route('/planificacion')
def planificacion_page():
    return render_template('planificacion.html')

@planning_bp.route('/api/dofa/suggest_axes', methods=['POST'])
@require_permission('planificacion')
def suggest_dofa_axes():
    try:
        data = request.json
        dofa_data = data.get('dofa_data')
        
        if not dofa_data:
            return jsonify({'status': 'error', 'message': 'No hay datos DOFA'})

        strategies = []
        for q in ['FO', 'DO', 'FA', 'DA']:
            if q in dofa_data:
                for s in dofa_data[q]:
                    if s.strip():
                        strategies.append(f"[{q}] {s.strip()}")

        if not strategies:
            return jsonify({'status': 'error', 'message': 'No hay estrategias para agrupar'})

        prompt = (
            "Eres un experto en planificación estratégica institucional. A continuación te presento una lista de "
            "estrategias resultantes de una matriz DOFA. Tu tarea es analizar estas estrategias y agruparlas en 3 a 5 "
            "'Ejes Estratégicos' coherentes.\n"
            "Responde ÚNICAMENTE con un JSON estrictamente válido que siga esta estructura exacta (sin markdown ni explicaciones adicionales):\n"
            "[\n"
            "  {\n"
            "    \"name\": \"Nombre del Eje (Ej: Calidad Académica)\",\n"
            "    \"description\": \"Descripción breve del eje\",\n"
            "    \"strategies\": [\"[FO] Estrategia exacta 1\", \"[DO] Estrategia exacta 2\"]\n"
            "  }\n"
            "]\n\n"
            "Lista de estrategias a agrupar:\n" + "\n".join(f"- {s}" for s in strategies)
        )

        response = call_ai(
            messages=[
                {"role": "system", "content": "Eres un sistema de procesamiento de datos en JSON puro. No uses formato markdown de bloque (```json). Devuelve el texto JSON directamente."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.3,
            max_tokens=2500
        )
        
        response = response.strip()
        if response.startswith('```json'):
            response = response[7:]
        if response.startswith('```'):
            response = response[3:]
        if response.endswith('```'):
            response = response[:-3]
            
        import json
        axes_suggestion = json.loads(response.strip())
        
        return jsonify({'status': 'success', 'axes': axes_suggestion})
    except Exception as e:
        print(f"Error en suggest_dofa_axes: {e}")
        return jsonify({'status': 'error', 'message': str(e)})


@planning_bp.route('/api/planning/migrate_dofa', methods=['POST'])
@require_permission('planificacion')
def migrate_dofa():
    import re
    try:
        data = request.json
        inst_id = data.get('inst_id')
        program_id = data.get('program_id', 0)
        structured_axes = data.get('structured_axes')
        dofa_data = data.get('dofa_data')
        
        if not inst_id:
            return jsonify({'status': 'error', 'message': 'Faltan datos requeridos'})

        migrated_count = 0
        if structured_axes:
            # Flujo Nuevo con Ejes Sugeridos por IA
            for axis in structured_axes:
                axis_name = axis.get('name', 'Nuevo Eje')
                axis_res = supabase.table('planning_axes').select('*').eq('inst_id', inst_id).eq('name', axis_name).execute()
                if not axis_res.data:
                    axis_insert = supabase.table('planning_axes').insert({
                        'inst_id': inst_id,
                        'name': axis_name,
                        'description': axis.get('description', '')
                    }).execute()
                    axis_id = axis_insert.data[0]['id']
                else:
                    axis_id = axis_res.data[0]['id']

                for strategy in axis.get('strategies', []):
                    quad_match = re.match(r'^\[(FO|DO|FA|DA)\]\s*(.*)', strategy)
                    if quad_match:
                        quadKey = quad_match.group(1)
                        desc = quad_match.group(2)
                    else:
                        quadKey = 'FO' # fallback
                        desc = strategy
                    
                    if desc.strip():
                        check_res = supabase.table('planning_strategies').select('id').eq('inst_id', inst_id).eq('quadrant', quadKey).eq('description', desc.strip()).execute()
                        if not check_res.data:
                            supabase.table('planning_strategies').insert({
                                'inst_id': inst_id,
                                'program_id': program_id,
                                'axis_id': axis_id,
                                'quadrant': quadKey,
                                'description': desc.strip()
                            }).execute()
                            migrated_count += 1
                        else:
                            strategy_id = check_res.data[0]['id']
                            supabase.table('planning_strategies').update({
                                'axis_id': axis_id
                            }).eq('id', strategy_id).execute()
                            migrated_count += 1
        elif dofa_data:
            # Flujo Antiguo/Fallback
            axis_res = supabase.table('planning_axes').select('*').eq('inst_id', inst_id).eq('name', 'General DOFA').execute()
            if not axis_res.data:
                axis_insert = supabase.table('planning_axes').insert({
                    'inst_id': inst_id,
                    'name': 'General DOFA',
                    'description': 'Eje creado automáticamente desde el Cruce DOFA'
                }).execute()
                axis_id = axis_insert.data[0]['id']
            else:
                axis_id = axis_res.data[0]['id']

            for quadKey in ['FO', 'DO', 'FA', 'DA']:
                if quadKey in dofa_data:
                    for strategy in dofa_data[quadKey]:
                        if strategy.strip():
                            check_res = supabase.table('planning_strategies').select('id').eq('inst_id', inst_id).eq('quadrant', quadKey).eq('description', strategy.strip()).execute()
                            if not check_res.data:
                                supabase.table('planning_strategies').insert({
                                    'inst_id': inst_id,
                                    'program_id': program_id,
                                    'axis_id': axis_id,
                                    'quadrant': quadKey,
                                    'description': strategy.strip()
                                }).execute()
                                migrated_count += 1
                            
        return jsonify({'status': 'success', 'migrated_count': migrated_count})
    except Exception as e:
        print(f"Error en migrate_dofa: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/tree', methods=['GET'])
@require_permission('planificacion')
def get_planning_tree():
    try:
        inst_id = get_active_inst_id(request.args.get('inst_id'))
            
        program_id = request.args.get('program_id')
        try:
            program_id = int(program_id) if program_id else 0
        except (ValueError, TypeError):
            program_id = 0
            
        if not inst_id:
            return jsonify({'status': 'error', 'message': 'inst_id is required'})

        axes = db_execute(
            lambda: supabase.table('planning_axes').select('*').eq('inst_id', inst_id).execute(),
            retries=3, label="planning_tree_axes"
        ).data or []
        
        strategies_query = supabase.table('planning_strategies').select('*').eq('inst_id', inst_id)
        if program_id != 0:
            # Herencia institucional: incluye proyectos propios del programa y los estratégicos institucionales (program_id=0)
            strategies_query = strategies_query.in_('program_id', [program_id, 0])
        strategies = db_execute(lambda: strategies_query.execute(), retries=3, label="planning_tree_strats").data or []
        
        strat_ids = [s['id'] for s in strategies] if strategies else []
        gen_objs = []
        if strat_ids:
            gen_objs = db_execute(
                lambda: supabase.table('planning_general_objectives').select('*').in_('strategy_id', strat_ids).execute(),
                retries=3, label="planning_tree_gen"
            ).data or []
            
        gen_obj_ids = [g['id'] for g in gen_objs] if gen_objs else []
        spec_objs = []
        if gen_obj_ids:
            spec_objs = db_execute(
                lambda: supabase.table('planning_specific_objectives').select('*').in_('general_objective_id', gen_obj_ids).execute(),
                retries=3, label="planning_tree_spec"
            ).data or []
            
        spec_obj_ids = [s['id'] for s in spec_objs] if spec_objs else []
        activities = []
        if spec_obj_ids:
            activities = db_execute(
                lambda: supabase.table('planning_activities').select('*').in_('specific_objective_id', spec_obj_ids).execute(),
                retries=3, label="planning_tree_acts"
            ).data or []

        # Cargar seguimiento anual de metas en 1 sola consulta
        annual_map = _get_annual_track_map(inst_id)

        act_by_spec = {}
        for a in activities:
            track = annual_map.get(f"act_{a['id']}")
            if track:
                track = _recompute_annual_entry(track)
                a['annual_tracking'] = track
                a['completitud_pct'] = track.get('completitud_pct', 0)
            else:
                st_low = str(a.get('status') or '').lower()
                a['annual_tracking'] = None
                a['completitud_pct'] = 100 if st_low == 'completado' else (50 if st_low == 'en progreso' else 0)
            act_by_spec.setdefault(a['specific_objective_id'], []).append(a)
            
        spec_by_gen = {}
        for s in spec_objs:
            s_acts = act_by_spec.get(s['id'], [])
            s['activities'] = s_acts
            s['completitud_pct'] = round(sum(x.get('completitud_pct', 0) for x in s_acts) / len(s_acts), 1) if s_acts else 0
            spec_by_gen.setdefault(s['general_objective_id'], []).append(s)
            
        gen_by_strat = {}
        for g in gen_objs:
            g_specs = spec_by_gen.get(g['id'], [])
            g['specific_objectives'] = g_specs
            g['completitud_pct'] = round(sum(x.get('completitud_pct', 0) for x in g_specs) / len(g_specs), 1) if g_specs else 0
            gen_by_strat.setdefault(g['strategy_id'], []).append(g)
            
        strat_by_axis = {}
        for s in strategies:
            s_gens = gen_by_strat.get(s['id'], [])
            s['general_objectives'] = s_gens
            s['inherited'] = bool(program_id != 0 and safe_int(s.get('program_id'), 0) == 0)
            s['completitud_pct'] = round(sum(x.get('completitud_pct', 0) for x in s_gens) / len(s_gens), 1) if s_gens else 0
            strat_by_axis.setdefault(s['axis_id'], []).append(s)
            
        tree = []
        for ax in axes:
            ax_strats = strat_by_axis.get(ax['id'], [])
            ax['strategies'] = ax_strats
            ax['completitud_pct'] = round(sum(x.get('completitud_pct', 0) for x in ax_strats) / len(ax_strats), 1) if ax_strats else 0
            if program_id == 0 or len(ax['strategies']) > 0:
                tree.append(ax)

        return jsonify({'status': 'success', 'tree': tree})
    except Exception as e:
        print(f"Error in planning tree: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/node', methods=['POST'])
@require_permission('planificacion')
def add_planning_node():
    try:
        data = request.json
        node_type = data.get('type')
        inst_id = data.get('inst_id')
        try:
            inst_id = int(inst_id)
        except (ValueError, TypeError):
            inst_id = 1
        parent_id = data.get('parent_id')
        
        if not node_type or not inst_id or not parent_id:
            return jsonify({'status': 'error', 'message': 'Faltan parámetros'})

        if node_type == 'strategy':
            program_id = data.get('program_id', 0)
            supabase.table('planning_strategies').insert({
                'inst_id': inst_id,
                'program_id': program_id,
                'axis_id': parent_id,
                'description': data.get('description', ''),
                'weight_percentage': data.get('weight_percentage', 0),
                'quadrant': data.get('quadrant', 'MANUAL')
            }).execute()
        elif node_type == 'gen_obj':
            supabase.table('planning_general_objectives').insert({
                'strategy_id': parent_id,
                'description': data.get('description', ''),
                'alignment_pdi': data.get('alignment_pdi', '')
            }).execute()
        elif node_type == 'spec_obj':
            supabase.table('planning_specific_objectives').insert({
                'general_objective_id': parent_id,
                'description': data.get('description', ''),
                'weight_percentage': data.get('weight_percentage', 0),
                'indicator_type': data.get('indicator_type', ''),
                'indicator_description': data.get('indicator_description', '')
            }).execute()
        elif node_type == 'activity':
            supabase.table('planning_activities').insert({
                'specific_objective_id': parent_id,
                'description': data.get('description', ''),
                'start_date': data.get('start_date'),
                'end_date': data.get('end_date'),
                'goal': data.get('goal', ''),
                'responsible': data.get('responsible', ''),
                'financial_budget': data.get('financial_budget', 0),
                'status': 'Pendiente'
            }).execute()
        else:
            return jsonify({'status': 'error', 'message': 'Tipo inválido'})

        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error in add planning node: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/node/edit', methods=['POST'])
@require_permission('planificacion')
def edit_planning_node():
    try:
        data = request.json
        node_type = data.get('type')
        node_id = data.get('id')
        
        if not node_type or not node_id:
            return jsonify({'status': 'error', 'message': 'Faltan parámetros'})

        table_map = {
            'axis': 'planning_axes',
            'strategy': 'planning_strategies',
            'gen_obj': 'planning_general_objectives',
            'spec_obj': 'planning_specific_objectives',
            'activity': 'planning_activities'
        }
        
        table_name = table_map.get(node_type)
        if not table_name:
            return jsonify({'status': 'error', 'message': 'Tipo inválido'})
            
        update_data = {}
        if 'description' in data: update_data['description'] = data['description']
        if 'name' in data: update_data['name'] = data['name']
        if 'weight_percentage' in data: update_data['weight_percentage'] = data['weight_percentage']
        if 'alignment_pdi' in data: update_data['alignment_pdi'] = data['alignment_pdi']
        if 'indicator_type' in data: update_data['indicator_type'] = data['indicator_type']
        if 'indicator_description' in data: update_data['indicator_description'] = data['indicator_description']
        if 'start_date' in data: update_data['start_date'] = data['start_date']
        if 'end_date' in data: update_data['end_date'] = data['end_date']
        if 'goal' in data: update_data['goal'] = data['goal']
        if 'responsible' in data: update_data['responsible'] = data['responsible']
        if 'financial_budget' in data: update_data['financial_budget'] = data['financial_budget']

        if update_data:
            supabase.table(table_name).update(update_data).eq('id', node_id).execute()
        return jsonify({'status': 'success'})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/node/delete', methods=['POST'])
@require_permission('planificacion')
def delete_planning_node():
    try:
        data = request.json
        node_type = data.get('type')
        node_id = data.get('id')
        
        if not node_type or not node_id:
            return jsonify({'status': 'error', 'message': 'Faltan parámetros'})

        table_map = {
            'axis': 'planning_axes',
            'strategy': 'planning_strategies',
            'gen_obj': 'planning_general_objectives',
            'spec_obj': 'planning_specific_objectives',
            'activity': 'planning_activities'
        }
        
        table_name = table_map.get(node_type)
        if not table_name:
            return jsonify({'status': 'error', 'message': 'Tipo inválido'})
            
        supabase.table(table_name).delete().eq('id', node_id).execute()
        
        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error deleting planning node: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/suggest', methods=['POST'])
@require_permission('planificacion')
def suggest_planning_node():
    try:
        data = request.json
        req_type = data.get('type')
        target_id = data.get('target_id')
        inst_id = data.get('inst_id')
        try:
            inst_id = int(inst_id)
        except (ValueError, TypeError):
            inst_id = 1
        
        if not req_type or not target_id:
            return jsonify({'status': 'error', 'message': 'Faltan parámetros'})

        prompt = ""
        
        if req_type == 'gen_obj':
            strat = supabase.table('planning_strategies').select('*').eq('id', target_id).execute().data
            if not strat:
                return jsonify({'status': 'error', 'message': 'Estrategia no encontrada'})
            context_text = strat[0]['description']
            prompt = f"Actúa como un experto en planificación estratégica institucional. Basado en la siguiente ESTRATEGIA: '{context_text}', redacta UN solo OBJETIVO GENERAL claro, medible y ambicioso que permita cumplir esta estrategia. No incluyas explicaciones, responde ÚNICAMENTE con el texto del objetivo."
            
        elif req_type == 'spec_obj':
            gen = supabase.table('planning_general_objectives').select('*').eq('id', target_id).execute().data
            if not gen:
                return jsonify({'status': 'error', 'message': 'Objetivo General no encontrado'})
            context_text = gen[0]['description']
            prompt = f"Actúa como un experto en planificación estratégica institucional. Basado en el siguiente OBJETIVO GENERAL: '{context_text}', redacta UN solo OBJETIVO ESPECÍFICO que divida o concrete el objetivo general. Debe ser preciso y orientarse a un resultado medible. No incluyas explicaciones, responde ÚNICAMENTE con el texto del objetivo."
            
        elif req_type == 'activity':
            spec = supabase.table('planning_specific_objectives').select('*').eq('id', target_id).execute().data
            if not spec:
                return jsonify({'status': 'error', 'message': 'Objetivo Específico no encontrado'})
            context_text = spec[0]['description']
            prompt = f"Actúa como un experto en planificación estratégica institucional. Basado en el siguiente OBJETIVO ESPECÍFICO: '{context_text}', redacta UNA ACTIVIDAD concreta, ejecutable y clara que contribuya a lograr ese objetivo. No incluyas explicaciones, responde ÚNICAMENTE con el texto de la actividad."
        
        if not prompt:
            return jsonify({'status': 'error', 'message': 'Tipo inválido'})

        suggestion = call_ai(
            messages=[
                {"role": "system", "content": "Eres un experto en Planeación Estratégica. Responde ÚNICAMENTE con el texto de la sugerencia, sin markdown ni explicaciones adicionales."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.7,
            max_tokens=500
        )
        
        suggestion = suggestion.strip()
        if suggestion.startswith('"') and suggestion.endswith('"'):
            suggestion = suggestion[1:-1]
        
        return jsonify({'status': 'success', 'suggestion': suggestion})
    except Exception as e:
        print(f"Error in suggest_planning_node: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/users', methods=['GET'])
@require_permission('planificacion')
def get_planning_users():
    """Retorna el listado de usuarios con rol y permisos habilitados en Planificación para la institución activa."""
    from utils.auth import get_permissions_for_inst
    try:
        raw_inst = request.args.get('inst_id')
        inst_id = get_active_inst_id(raw_inst)

        # Roles permitidos según la matriz de permisos de la institución (+ roles operativos/directivos base)
        perm_roles = set(get_permissions_for_inst(inst_id).get('planificacion') or [])
        allowed_roles = (perm_roles | {'admin', 'inst_admin', 'lider', 'operativo'}) - {'estudiante'}

        res = db_execute(
            lambda: supabase.table('users').select('id, name, email, role, inst_id').execute(),
            retries=2,
            label=f"planning_users_{inst_id}"
        )
        all_users = res.data or []
        users = [
            u for u in all_users
            if (u.get('role') or '').lower() in allowed_roles
            and (
                u.get('inst_id') == inst_id
                or (u.get('inst_id') is None and (u.get('role') or '').lower() in ('admin', 'super_admin'))
            )
        ]
        # Fallback: si la institución consultada era un id temporal (ej. user.id del superadmin), incluir usuarios con permisos
        if not users and all_users:
            users = [u for u in all_users if (u.get('role') or '').lower() in allowed_roles]

        role_order = {'admin': 0, 'inst_admin': 1, 'lider': 2, 'operativo': 3, 'consultor': 4, 'auditor': 5}
        users.sort(key=lambda u: (role_order.get((u.get('role') or '').lower(), 99), (u.get('name') or u.get('email') or '').lower()))
        return jsonify({'status': 'success', 'users': users, 'inst_id': inst_id})
    except Exception as e:
        print(f"Error in get_planning_users: {e}")
        return jsonify({'status': 'error', 'message': str(e)})



# ══════════════════════════════════════════════════════════════════


import json
from datetime import datetime

@planning_bp.route('/api/planning/activity/alert/<int:act_id>', methods=['POST'])
@require_permission('planificacion')
def add_activity_alert(act_id):
    try:
        data = request.json
        inst_id = safe_int(data.get('inst_id'), 1)
        program_id = safe_int(data.get('program_id'), 0)
        if program_id == 0: program_id = None
        message = data.get('message', 'Alerta de Planificación')
        sender = data.get('sender', 'Sistema')
        responsible_email = data.get('responsible_email')

        if not responsible_email:
            return jsonify({'status': 'error', 'message': 'No hay responsable asignado'})

        # 1. Guardar en notificaciones
        supabase.table('notificaciones').insert({
            'inst_id': inst_id,
            'program_id': program_id,
            'usuario_email': responsible_email,
            'tipo': 'alerta_planificacion',
            'titulo': 'Alerta de Actividad',
            'mensaje': message,
            'leido': False
        }).execute()

        # 2. Guardar en statistics (logs de la actividad)
        table_id = f"PLANNING_ACT_LOGS_{act_id}"
        stats_res = supabase.table('statistics').select('*').eq('table_id', table_id).execute().data
        
        new_log = {
            'date': datetime.now().isoformat(),
            'message': message,
            'sender': sender
        }
        
        if stats_res:
            logs = json.loads(stats_res[0]['data_json']) if isinstance(stats_res[0]['data_json'], str) else stats_res[0]['data_json']
            if not isinstance(logs, list): logs = []
            logs.append(new_log)
            supabase.table('statistics').update({'data_json': logs}).eq('id', stats_res[0]['id']).execute()
        else:
            supabase.table('statistics').insert({
                'inst_id': inst_id,
                'program_id': program_id,
                'table_id': table_id,
                'data_json': [new_log]
            }).execute()

        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error in add_activity_alert: {e}")
        return jsonify({'status': 'error', 'message': str(e)})


@planning_bp.route('/api/planning/activity/finance/<int:act_id>', methods=['POST'])
@require_permission('planificacion')
def update_activity_finance(act_id):
    try:
        data = request.json
        inst_id = safe_int(data.get('inst_id'), 1)
        program_id = safe_int(data.get('program_id'), 0)
        if program_id == 0: program_id = None
        executed_budget = float(data.get('executed_budget', 0))
        executed_hours = float(data.get('executed_hours', 0))

        table_id = f"PLANNING_ACT_FINANCE_{act_id}"
        stats_res = supabase.table('statistics').select('*').eq('table_id', table_id).execute().data
        
        finance_data = {
            'executed_budget': executed_budget,
            'executed_hours': executed_hours,
            'updated_at': datetime.now().isoformat()
        }
        
        if stats_res:
            supabase.table('statistics').update({'data_json': finance_data}).eq('id', stats_res[0]['id']).execute()
        else:
            supabase.table('statistics').insert({
                'inst_id': inst_id,
                'program_id': program_id,
                'table_id': table_id,
                'data_json': finance_data
            }).execute()

        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error in update_activity_finance: {e}")
        return jsonify({'status': 'error', 'message': str(e)})


@planning_bp.route('/api/planning/activity/evidence/<int:act_id>', methods=['POST'])
@require_permission('planificacion')
def add_activity_evidence(act_id):
    try:
        inst_id = safe_int(request.form.get('inst_id'), 1)
        program_id = safe_int(request.form.get('program_id'), 0)
        if program_id == 0: program_id = None
        uploader = request.form.get('uploader', 'Usuario')
        
        if 'file' not in request.files:
            return jsonify({'status': 'error', 'message': 'No file uploaded'})
            
        file = request.files['file']
        if file.filename == '':
            return jsonify({'status': 'error', 'message': 'No file selected'})

        import uuid, os
        file_ext = os.path.splitext(file.filename)[1]
        unique_name = f"{uuid.uuid4()}{file_ext}"
        storage_path = f"inst_{inst_id}/prog_{program_id}/planning/{act_id}/{unique_name}"
        
        file_bytes = file.read()
        res = supabase.storage.from_('evidencias').upload(storage_path, file_bytes)
        
        # Get public url
        url_res = supabase.storage.from_('evidencias').get_public_url(storage_path)
        file_url = url_res if isinstance(url_res, str) else url_res.get('publicURL', '')

        table_id = f"PLANNING_ACT_EVID_{act_id}"
        stats_res = supabase.table('statistics').select('*').eq('table_id', table_id).execute().data
        
        new_ev = {
            'name': file.filename,
            'url': storage_path,
            'public_url': file_url,
            'date': datetime.now().isoformat(),
            'uploader': uploader
        }
        
        if stats_res:
            evs = json.loads(stats_res[0]['data_json']) if isinstance(stats_res[0]['data_json'], str) else stats_res[0]['data_json']
            if not isinstance(evs, list): evs = []
            evs.append(new_ev)
            supabase.table('statistics').update({'data_json': evs}).eq('id', stats_res[0]['id']).execute()
        else:
            supabase.table('statistics').insert({
                'inst_id': inst_id,
                'program_id': program_id,
                'table_id': table_id,
                'data_json': [new_ev]
            }).execute()

        return jsonify({'status': 'success', 'evidence': new_ev})
    except Exception as e:
        print(f"Error in add_activity_evidence: {e}")
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/activity/evidence/<int:act_id>', methods=['DELETE'])
@require_permission('planificacion')
def delete_activity_evidence(act_id):
    try:
        data = request.json
        url_to_delete = data.get('url')
        if not url_to_delete:
            return jsonify({'status': 'error', 'message': 'Missing url'})
            
        table_id = f"PLANNING_ACT_EVID_{act_id}"
        stats_res = supabase.table('statistics').select('*').eq('table_id', table_id).execute().data
        if not stats_res:
            return jsonify({'status': 'error', 'message': 'No evidences found'})
            
        evs = json.loads(stats_res[0]['data_json']) if isinstance(stats_res[0]['data_json'], str) else stats_res[0]['data_json']
        new_evs = [ev for ev in evs if ev.get('url') != url_to_delete]
        
        try:
            supabase.storage.from_('evidencias').remove([url_to_delete])
        except Exception as e_storage:
            print(f"Storage remove error: {e_storage}")
            
        supabase.table('statistics').update({'data_json': new_evs}).eq('id', stats_res[0]['id']).execute()
        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error deleting evidence: {e}")
        return jsonify({'status': 'error', 'message': str(e)})


@planning_bp.route('/api/cron/planning_alerts', methods=['GET', 'POST'])
def cron_planning_alerts():
    try:
        activities = supabase.table('planning_activities').select('*').neq('status', 'Cumplido').execute().data
        if not activities:
            return jsonify({'status': 'success', 'message': 'No pending activities'})
            
        alerts_sent = 0
        now = datetime.now()
        
        for act in activities:
            if not act.get('end_date'): continue
            if not act.get('responsible'): continue
            
            try:
                end_date = datetime.strptime(act['end_date'], "%Y-%m-%d")
            except:
                continue
                
            delta = end_date - now
            if delta.days <= 1:
                act_id = act['id']
                table_id = f"PLANNING_ACT_LOGS_{act_id}"
                stats_res = supabase.table('statistics').select('data_json, id').eq('table_id', table_id).execute().data
                
                already_sent_today = False
                if stats_res:
                    logs = json.loads(stats_res[0]['data_json']) if isinstance(stats_res[0]['data_json'], str) else stats_res[0]['data_json']
                    if isinstance(logs, list):
                        for log in logs:
                            if log.get('sender') == 'CronBot' and log.get('date', '').startswith(now.strftime("%Y-%m-%d")):
                                already_sent_today = True
                                break
                                
                if not already_sent_today:
                    message = f"ALERTA AUTOMÁTICA: La actividad '{act['description']}' vence el {act['end_date']}."
                    
                    supabase.table('notificaciones').insert({
                        'inst_id': 1,
                        'program_id': 0,
                        'usuario_email': act['responsible'],
                        'tipo': 'alerta_planificacion_cron',
                        'titulo': 'Vencimiento Próximo/Cumplido',
                        'mensaje': message,
                        'leido': False
                    }).execute()
                    
                    new_log = {
                        'date': now.isoformat(),
                        'message': message,
                        'sender': 'CronBot'
                    }
                    if stats_res:
                        logs = json.loads(stats_res[0]['data_json']) if isinstance(stats_res[0]['data_json'], str) else stats_res[0]['data_json']
                        if not isinstance(logs, list): logs = []
                        logs.append(new_log)
                        supabase.table('statistics').update({'data_json': logs}).eq('id', stats_res[0]['id']).execute()
                    else:
                        supabase.table('statistics').insert({
                            'inst_id': 1,
                            'program_id': 0,
                            'table_id': table_id,
                            'data_json': [new_log]
                        }).execute()
                    alerts_sent += 1

        return jsonify({'status': 'success', 'alerts_sent': alerts_sent})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': str(e)})

@planning_bp.route('/api/planning/reports/finance', methods=['GET'])
@require_permission('planificacion')
def report_finance():
    try:
        inst_id = request.args.get('inst_id', 1, type=int)
        program_id = request.args.get('program_id', 0, type=int)
        
        # We need strategies, general_objectives, specific_objectives, activities, and their finance data
        axes = supabase.table('planning_axes').select('*').eq('inst_id', inst_id).execute().data
        
        strategies_query = supabase.table('planning_strategies').select('*').eq('inst_id', inst_id)
        if program_id != 0:
            strategies_query = strategies_query.eq('program_id', program_id)
        strategies = strategies_query.execute().data
        gen_objs = supabase.table('planning_general_objectives').select('*').execute().data
        spec_objs = supabase.table('planning_specific_objectives').select('*').execute().data
        activities = supabase.table('planning_activities').select('*').execute().data
        
        stats_res = supabase.table('statistics').select('*').like('table_id', 'PLANNING_ACT_FINANCE_%').execute().data
        finance_map = {}
        for s in stats_res:
            try:
                act_id = int(s['table_id'].replace('PLANNING_ACT_FINANCE_', ''))
                finance_map[act_id] = json.loads(s['data_json']) if isinstance(s['data_json'], str) else s['data_json']
            except:
                pass
                
        # Aggregate logic
        act_by_spec = {}
        for a in activities:
            f = finance_map.get(a['id'], {})
            a['executed_budget'] = f.get('executed_budget', 0)
            a['financial_budget'] = float(a.get('financial_budget') or 0)
            act_by_spec.setdefault(a['specific_objective_id'], []).append(a)
            
        spec_by_gen = {}
        for s in spec_objs:
            acts = act_by_spec.get(s['id'], [])
            s['activities'] = acts
            s['projected_budget'] = sum(a['financial_budget'] for a in acts)
            s['executed_budget'] = sum(a['executed_budget'] for a in acts)
            spec_by_gen.setdefault(s['general_objective_id'], []).append(s)
            
        gen_by_strat = {}
        for g in gen_objs:
            specs = spec_by_gen.get(g['id'], [])
            g['specific_objectives'] = specs
            g['projected_budget'] = sum(s['projected_budget'] for s in specs)
            g['executed_budget'] = sum(s['executed_budget'] for s in specs)
            gen_by_strat.setdefault(g['strategy_id'], []).append(g)
            
        report = []
        total_projected = 0
        total_executed = 0
        
        for st in strategies:
            gens = gen_by_strat.get(st['id'], [])
            st['general_objectives'] = gens
            proj = sum(g['projected_budget'] for g in gens)
            exec_b = sum(g['executed_budget'] for g in gens)
            
            st['projected_budget'] = proj
            st['executed_budget'] = exec_b
            total_projected += proj
            total_executed += exec_b
            
            report.append({
                'id': st['id'],
                'description': st['description'],
                'projected': proj,
                'executed': exec_b,
                'difference': proj - exec_b,
                'children': [{
                    'id': g['id'],
                    'description': g['description'],
                    'projected': g['projected_budget'],
                    'executed': g['executed_budget'],
                    'difference': g['projected_budget'] - g['executed_budget'],
                    'children': [{
                        'id': s['id'],
                        'description': s['description'],
                        'projected': s['projected_budget'],
                        'executed': s['executed_budget'],
                        'difference': s['projected_budget'] - s['executed_budget'],
                        'children': [{
                            'id': a['id'],
                            'description': a['description'],
                            'projected': a['financial_budget'],
                            'executed': a['executed_budget'],
                            'difference': a['financial_budget'] - a['executed_budget'],
                            'status': a['status']
                        } for a in s['activities']]
                    } for s in g['specific_objectives']]
                } for g in gens]
            })
            
        return jsonify({
            'status': 'success',
            'report': report,
            'total_projected': total_projected,
            'total_executed': total_executed,
            'total_difference': total_projected - total_executed
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': str(e)})



@planning_bp.route('/api/planning/activity/evidences/<int:act_id>', methods=['GET'])
@require_permission('planificacion')
def get_activity_evidences(act_id):
    try:
        table_id = f"PLANNING_ACT_EVID_{act_id}"
        stats_res = supabase.table('statistics').select('*').eq('table_id', table_id).execute().data
        if not stats_res:
            return jsonify({'status': 'success', 'evidences': []})
        
        import json
        evs = stats_res[0]['data_json']
        if isinstance(evs, str):
            evs = json.loads(evs)
        return jsonify({'status': 'success', 'evidences': evs})
    except Exception as e:
        print(f"Error in get_activity_evidences: {e}")
        return jsonify({'status': 'error', 'message': str(e)})


# ==============================================================================
# IMPORTADOR IA DE PLAN DE DESARROLLO (PDF / EXCEL / WORD) + CONTROL ANUAL METAS
# ==============================================================================

def _get_annual_track_map(inst_id):
    """Lee el mapa de seguimiento anual de metas estratégicas desde statistics."""
    table_id = f"PLANNING_ANNUAL_TRACK_{inst_id}"
    try:
        res = db_execute(
            lambda: supabase.table('statistics').select('id, data_json').eq('table_id', table_id).limit(1).execute(),
            retries=2, label=f"get_{table_id}"
        )
        if res.data and res.data[0].get('data_json'):
            raw = res.data[0]['data_json']
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(parsed, dict):
                return parsed
    except Exception as e:
        print(f"[Planning Annual Track] fetch warning: {e}")
    return {}


def _save_annual_track_map(inst_id, track_map):
    """Guarda el mapa de seguimiento anual de metas en statistics con clave única por institución."""
    table_id = f"PLANNING_ANNUAL_TRACK_{inst_id}"
    check = db_execute(
        lambda: supabase.table('statistics').select('id').eq('table_id', table_id).limit(1).execute(),
        retries=3, label=f"check_{table_id}"
    )
    if check.data:
        db_execute(
            lambda: supabase.table('statistics').update({'data_json': track_map}).eq('id', check.data[0]['id']).execute(),
            retries=3, label=f"update_{table_id}"
        )
    else:
        db_execute(
            lambda: supabase.table('statistics').insert({
                'inst_id': int(inst_id),
                'program_id': None,
                'table_id': table_id,
                'data_json': track_map
            }).execute(),
            retries=3, label=f"insert_{table_id}"
        )
    return True


def _recompute_annual_entry(entry):
    """Calcula el porcentaje de completitud acumulada a partir de metas anuales y logros registrados."""
    if not isinstance(entry, dict):
        return entry
    metas_anuales = entry.get('metas_anuales') or {}
    sum_meta_anual = 0.0
    sum_logrado = 0.0
    for yr, ydata in metas_anuales.items():
        if isinstance(ydata, dict):
            try:
                sum_meta_anual += float(ydata.get('meta') or 0)
            except (TypeError, ValueError):
                pass
            try:
                sum_logrado += float(ydata.get('logrado') or 0)
            except (TypeError, ValueError):
                pass
    try:
        meta_total = float(entry.get('meta_total') or 0)
    except (TypeError, ValueError):
        meta_total = 0.0
    effective_meta = meta_total if meta_total > 0 else sum_meta_anual
    if effective_meta > 0:
        pct = round(min(100.0, max(0.0, (sum_logrado / effective_meta) * 100.0)), 1)
    else:
        pct = 100.0 if entry.get('completado') else 0.0

    entry['meta_total'] = effective_meta
    entry['total_logrado'] = round(sum_logrado, 2)
    entry['completitud_pct'] = pct
    entry['completado'] = pct >= 100.0
    return entry


def _extract_plan_document_text(file_storage):
    """Extrae texto estructurado desde PDF, Excel (.xlsx/.xls), Word (.docx) o texto plano."""
    filename = file_storage.filename or ""
    ext = os.path.splitext(filename)[1].lower()
    content_bytes = file_storage.read()
    file_storage.seek(0)
    text_parts = []

    if ext == '.pdf':
        import PyPDF2
        reader = PyPDF2.PdfReader(io.BytesIO(content_bytes))
        for idx_p, page in enumerate(reader.pages):
            pt = (page.extract_text() or "").strip()
            if pt:
                text_parts.append(f"--- [Página {idx_p + 1}] ---\n{pt}")
    elif ext in ('.xlsx', '.xls'):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(content_bytes), data_only=True)
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_txt = []
                for row in ws.iter_rows(values_only=True):
                    vals = [str(c).strip() if c is not None else "" for c in row]
                    if any(vals):
                        rows_txt.append(" | ".join(vals))
                if rows_txt:
                    text_parts.append(f"=== HOJA EXCEL: {sheet_name} ===\n" + "\n".join(rows_txt[:400]))
        except Exception:
            import pandas as pd
            xls = pd.ExcelFile(io.BytesIO(content_bytes))
            for sheet_name in xls.sheet_names:
                df = xls.parse(sheet_name).fillna('')
                text_parts.append(f"=== HOJA EXCEL: {sheet_name} ===\n{df.to_csv(index=False, sep='|')}")
    elif ext in ('.docx', '.doc'):
        try:
            import docx
            doc = docx.Document(io.BytesIO(content_bytes))
            for p in doc.paragraphs:
                if p.text.strip():
                    text_parts.append(p.text.strip())
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip().replace('\n', ' ') for c in row.cells]
                    if any(cells):
                        text_parts.append("| " + " | ".join(cells) + " |")
        except Exception:
            import docx2txt
            text_parts.append(docx2txt.process(io.BytesIO(content_bytes)) or "")
    else:
        text_parts.append(content_bytes.decode('utf-8', errors='ignore'))

    return "\n\n".join(text_parts).strip()


def _repair_truncated_json(text):
    """Intenta cerrar un JSON truncado recortando hasta el último objeto/valor completo y cerrando la pila de llaves/corchetes."""
    s = text.strip()
    start = s.find('{')
    if start == -1:
        return s
    s = s[start:]

    # Quitar comas colgantes antes de cierre
    s = re.sub(r',\s*([\}\]])', r'\1', s)

    def _close_open_delimiters(chunk):
        stack = []
        in_str = False
        esc = False
        for ch in chunk:
            if esc:
                esc = False
                continue
            if ch == '\\' and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch in '{[':
                stack.append('}' if ch == '{' else ']')
            elif ch in '}]':
                if stack and stack[-1] == ch:
                    stack.pop()
        out = chunk.rstrip()
        if in_str:
            out += '"'
        out = re.sub(r'[:,]\s*$', '', out)
        out = re.sub(r',\s*([\}\]])', r'\1', out)
        return out + ''.join(reversed(stack))

    # Intentar cerrando directamente, o retrocediendo hasta el último '}' válido
    candidate = _close_open_delimiters(s)
    try:
        return json.loads(candidate)
    except Exception:
        pass

    pos = len(s)
    for _ in range(40):
        pos = s.rfind('}', 0, pos)
        if pos <= 10:
            break
        sub = s[:pos + 1]
        cand = _close_open_delimiters(sub)
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


def _safe_parse_pdi_json(raw_text):
    """Parsea JSON devuelto por la IA con auto-reparación ante comas sobrantes, comillas internas o truncamiento."""
    cleaned = re.sub(r'^```(?:json)?\s*', '', (raw_text or '').strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*```$', '', cleaned).strip()
    start = cleaned.find('{')
    if start != -1:
        cleaned = cleaned[start:]

    # 1. Intento directo
    try:
        return json.loads(cleaned)
    except Exception:
        pass

    # 2. Limpieza de comas colgantes y saltos de línea/tabs crudos
    norm = re.sub(r',\s*([\}\]])', r'\1', cleaned)
    norm = norm.replace('\r\n', '\n').replace('\t', ' ')
    try:
        return json.loads(norm)
    except json.JSONDecodeError as err:
        # 3. Reparación iterativa de comillas dobles sin escapar dentro de strings (Expecting ',' delimiter)
        fixed = norm
        for _ in range(25):
            try:
                return json.loads(fixed)
            except json.JSONDecodeError as e2:
                idx = e2.pos
                if idx <= 0 or idx >= len(fixed):
                    break
                # Buscar la comilla doble problemática justo antes de e2.pos y escaparla
                q_pos = fixed.rfind('"', max(0, idx - 80), idx)
                if q_pos != -1 and (q_pos == 0 or fixed[q_pos - 1] != '\\'):
                    fixed = fixed[:q_pos] + '\\"' + fixed[q_pos + 1:]
                else:
                    break

        # 4. Rescate por truncamiento cerrando llaves/corchetes desde el último bloque completo
        repaired = _repair_truncated_json(norm)
        if isinstance(repaired, dict) and repaired.get('axes'):
            return repaired
        raise err


def _hydrate_pdi_annual_goals(axes, anio_inicio, anio_fin):
    """Construye automáticamente metas_anuales por año a partir de meta_numerica y el rango de fechas de cada actividad."""
    for ax in (axes or []):
        for st in (ax.get('strategies') or []):
            for go in (st.get('general_objectives') or []):
                for so in (go.get('specific_objectives') or []):
                    for act in (so.get('activities') or []):
                        s_yr = anio_inicio
                        e_yr = anio_fin
                        try:
                            if act.get('start_date') and len(str(act['start_date'])) >= 4:
                                s_yr = int(str(act['start_date'])[:4])
                            if act.get('end_date') and len(str(act['end_date'])) >= 4:
                                e_yr = int(str(act['end_date'])[:4])
                        except (TypeError, ValueError):
                            pass
                        if e_yr < s_yr:
                            e_yr = s_yr
                        if e_yr - s_yr > 10:
                            e_yr = s_yr + 10

                        try:
                            meta_num = float(act.get('meta_numerica') or 100)
                        except (TypeError, ValueError):
                            meta_num = 100.0
                        act['meta_numerica'] = meta_num
                        act.setdefault('unidad', '%')
                        act.setdefault('is_strategic', (e_yr > s_yr) or True)

                        existing_annual = act.get('metas_anuales')
                        compact_annual = act.get('anuales')
                        if isinstance(compact_annual, dict) and compact_annual:
                            act['metas_anuales'] = {
                                str(y): {'meta': float(v or 0), 'logrado': 0, 'observaciones': ''}
                                for y, v in compact_annual.items()
                            }
                        elif not isinstance(existing_annual, dict) or not existing_annual:
                            yrs = [str(y) for y in range(s_yr, e_yr + 1)]
                            per_yr = round(meta_num / len(yrs), 2) if yrs else meta_num
                            act['metas_anuales'] = {
                                y: {'meta': per_yr, 'logrado': 0, 'observaciones': ''} for y in yrs
                            }
    return axes


def _build_fallback_deployment_for_project(proj, anio_inicio, anio_fin):
    """Despliegue determinístico de respaldo (2 OE x 2 actividades secuenciales) si un lote de Etapa 2 fallara."""
    p_name = (proj.get('description') or 'Proyecto Estratégico').strip()
    p_goal = (proj.get('goal') or '100% de cumplimiento del proyecto').strip()
    p_resp = (proj.get('responsible_suggested') or '').strip()
    p_ind = (proj.get('indicator_description') or f'Porcentaje de avance de {p_name[:60]}').strip()
    try:
        p_budget = float(proj.get('financial_budget') or 0)
    except (TypeError, ValueError):
        p_budget = 0.0
    mid_yr = min(anio_fin, anio_inicio + max(1, (anio_fin - anio_inicio) // 2))
    return [
        {
            "description": f"Diseñar y estructurar la fase técnica y operativa de: {p_name}",
            "weight_percentage": 50,
            "indicator_type": "Porcentaje",
            "indicator_description": f"Nivel de estructuración y puesta en marcha ({p_ind})",
            "activities": [
                {
                    "description": f"1. Diagnóstico de línea base y formulación técnica para {p_name}",
                    "start_date": f"{anio_inicio}-01-15",
                    "end_date": f"{anio_inicio}-12-15",
                    "goal": f"Documento técnico y línea base aprobada ({p_goal})",
                    "meta_numerica": 100,
                    "unidad": "%",
                    "financial_budget": round(p_budget * 0.3, 2),
                    "responsible_suggested": p_resp,
                    "is_strategic": True
                },
                {
                    "description": f"2. Implementación y despliegue operativo de {p_name}",
                    "start_date": f"{min(anio_fin, anio_inicio + 1)}-01-15",
                    "end_date": f"{mid_yr}-12-15",
                    "goal": p_goal,
                    "meta_numerica": 100,
                    "unidad": "%",
                    "financial_budget": round(p_budget * 0.5, 2),
                    "responsible_suggested": p_resp,
                    "is_strategic": True
                }
            ]
        },
        {
            "description": f"Evaluar impacto, asegurar sostenibilidad y consolidar resultados de: {p_name}",
            "weight_percentage": 50,
            "indicator_type": "Porcentaje",
            "indicator_description": p_ind,
            "activities": [
                {
                    "description": f"1. Seguimiento anual de indicadores y ajustes de mejora continua para {p_name}",
                    "start_date": f"{mid_yr}-01-15",
                    "end_date": f"{anio_fin}-06-30",
                    "goal": f"Informes anuales de seguimiento y mejora ({p_goal})",
                    "meta_numerica": 100,
                    "unidad": "%",
                    "financial_budget": round(p_budget * 0.1, 2),
                    "responsible_suggested": p_resp,
                    "is_strategic": True
                },
                {
                    "description": f"2. Evaluación final de impacto y cierre verificable de metas de {p_name}",
                    "start_date": f"{anio_fin}-07-01",
                    "end_date": f"{anio_fin}-12-15",
                    "goal": p_goal,
                    "meta_numerica": 100,
                    "unidad": "%",
                    "financial_budget": round(p_budget * 0.1, 2),
                    "responsible_suggested": p_resp,
                    "is_strategic": True
                }
            ]
        }
    ]


def _deploy_projects_batch_ai(axis_name, batch_projects, anio_inicio, anio_fin, inst_id):
    """Etapa 2: despliega un lote de proyectos (Objetivos Generales) en máx 3 Objetivos Específicos y máx 3 Actividades secuenciales."""
    sys_p = (
        "Eres un Director Experto en Planeación Estratégica y Formulación de Proyectos Institucionales. "
        "Para cada proyecto entregado (que es un Objetivo General), debes desplegarlo analíticamente en: "
        "- Entre 2 y MÁXIMO 3 Objetivos Específicos (pesos deben sumar 100%). "
        "- Entre 2 y MÁXIMO 3 Actividades por cada Objetivo Específico, ordenadas en SECUENCIA LÓGICA temporal y operativa "
        "(1. Diagnóstico/Diseño -> 2. Implementación/Ejecución -> 3. Seguimiento/Evaluación/Cierre), con fechas escalonadas reales. "
        "NO cambies ni resumas el código ni el nombre del proyecto. Responde SOLO con JSON válido (RFC 8259), sin markdown y sin comillas dobles internas."
    )
    compact_in = [
        {
            "pid": p["_pid"],
            "proyecto": p.get("description", ""),
            "meta_pdi": p.get("goal", ""),
            "indicador_pdi": p.get("indicator_description", ""),
            "responsable_pdi": p.get("responsible_suggested", ""),
            "presupuesto": p.get("financial_budget", 0)
        }
        for p in batch_projects
    ]
    usr_p = f"""Eje Estratégico: {axis_name}
Horizonte del Plan: {anio_inicio} - {anio_fin}

PROYECTOS (OBJETIVOS GENERALES) A DESPLEGAR EN SECUENCIA LÓGICA:
{json.dumps(compact_in, ensure_ascii=False)}

Devuelve ÚNICAMENTE un JSON válido con esta estructura EXACTA:
{{
  "deployments": [
    {{
      "pid": "p_0",
      "specific_objectives": [
        {{
          "description": "Objetivo específico concreto y medible (MÁXIMO 3 por proyecto)",
          "weight_percentage": 50,
          "indicator_type": "Porcentaje",
          "indicator_description": "Indicador verificable",
          "activities": [
            {{
              "description": "Paso 1 en secuencia lógica: Diagnóstico / Diseño...",
              "start_date": "{anio_inicio}-01-15",
              "end_date": "{min(anio_fin, anio_inicio + 1)}-12-15",
              "goal": "Meta concreta verificable",
              "meta_numerica": 100,
              "unidad": "%",
              "financial_budget": 0,
              "responsible_suggested": "Dependencia o cargo",
              "is_strategic": true
            }}
          ]
        }}
      ]
    }}
  ]
}}

REGLAS ESTRICTAS:
1. Incluye TODOS los pid recibidos ({len(batch_projects)} proyectos).
2. MÁXIMO 3 specific_objectives por proyecto (idealmente 2 o 3).
3. MÁXIMO 3 activities por cada specific_objective (idealmente 2 o 3), siempre en SECUENCIA LÓGICA con fechas progresivas dentro de {anio_inicio}-{anio_fin}.
4. Nunca uses comillas dobles dentro de los textos (usa comillas simples)."""

    try:
        raw = call_ai(
            [{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}],
            max_tokens=24576,
            temperature=0.2,
            inst_id=inst_id
        )
        parsed = _safe_parse_pdi_json(raw)
        dep_map = {}
        for d in (parsed.get("deployments") or []):
            pid = d.get("pid")
            sos = (d.get("specific_objectives") or [])[:3]
            clean_sos = []
            for so in sos:
                if not isinstance(so, dict):
                    continue
                so_copy = dict(so)
                so_copy["activities"] = [a for a in (so.get("activities") or []) if isinstance(a, dict)][:3]
                if so_copy["activities"]:
                    clean_sos.append(so_copy)
            if pid and clean_sos:
                dep_map[pid] = clean_sos
        return dep_map
    except Exception as e:
        print(f"[PDI Stage 2 Batch Warning] {axis_name}: {e}")
        return {}


@planning_bp.route('/api/planning/import_pdi/analyze', methods=['POST'])
@require_permission('planificacion')
def analyze_pdi_document():
    """Analiza profundamente en 2 etapas un Plan de Desarrollo (PDF, Excel, Word o texto) respetando literalmente
    sus ejes y TODOS sus proyectos articulados, desplegándolos en máx 3 objetivos específicos y máx 3 actividades secuenciales."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    try:
        inst_id = get_active_inst_id(request.form.get('inst_id'))
        plan_name = (request.form.get('plan_name') or '').strip()
        anio_inicio = safe_int(request.form.get('anio_inicio'), datetime.now().year)
        anio_fin = safe_int(request.form.get('anio_fin'), anio_inicio + 3)
        if anio_fin < anio_inicio:
            anio_fin = anio_inicio
        direct_text = (request.form.get('direct_text') or '').strip()

        extracted_text = ""
        source_filename = "Texto directo"
        if 'file' in request.files and request.files['file'].filename:
            f = request.files['file']
            source_filename = f.filename
            extracted_text = _extract_plan_document_text(f)

        full_text = (extracted_text + "\n\n" + direct_text).strip()
        if len(full_text) < 40:
            return jsonify({'status': 'error', 'message': 'El archivo o texto no contiene información suficiente para analizar el Plan de Desarrollo.'}), 400

        # Preservar el documento completo (hasta 140,000 chars sin mutilar tablas intermedias de proyectos)
        if len(full_text) > 140000:
            full_text = full_text[:115000] + "\n\n[... ANEXO FINAL ...]\n\n" + full_text[-25000:]

        # =====================================================================
        # ETAPA 1: EXTRACCIÓN LITERAL Y EXHAUSTIVA DE EJES, ESTRATEGIAS Y TODOS LOS PROYECTOS
        # =====================================================================
        stage1_system = (
            "Eres un Auditor Senior de Planeación Estratégica Institucional. Tu trabajo es realizar una lectura analítica EXHAUSTIVA "
            "del Plan de Desarrollo aprobado y extraer TODOS sus Ejes Estratégicos, sus Estrategias/Líneas/Programas y la TOTALIDAD "
            "de los Proyectos articulados (aunque sean 30, 50 o más proyectos). "
            "PROHIBIDO sintetizar, fusionar, omitir o cambiar el texto oficial de los Ejes y Proyectos: debes conservar fielmente la redacción del documento. "
            "Responde ÚNICAMENTE con JSON válido (RFC 8259), sin markdown y sin comillas dobles dentro de los valores de texto."
        )
        stage1_user = f"""Realiza el inventario analítico COMPLETO y FIEL del siguiente Plan de Desarrollo:
- Nombre referencial: {plan_name or source_filename}
- Horizonte: {anio_inicio} - {anio_fin}

TEXTO COMPLETO DEL PLAN DE DESARROLLO:
{full_text}

Devuelve ÚNICAMENTE un JSON válido con esta estructura EXACTA:
{{
  "plan_meta": {{
    "nombre_plan": "Nombre oficial exacto del Plan de Desarrollo",
    "acto_aprobacion": "Acuerdo / Resolución / Acta de aprobación si aparece",
    "anio_inicio": {anio_inicio},
    "anio_fin": {anio_fin},
    "resumen_ejecutivo": "Resumen analítico de 2 líneas del Plan"
  }},
  "axes": [
    {{
      "name": "TEXTO EXACTO DEL EJE ESTRATÉGICO TAL COMO APARECE EN EL DOCUMENTO (NO SINTETIZAR)",
      "description": "Descripción fiel del eje según el documento",
      "strategies": [
        {{
          "description": "Nombre exacto de la Línea / Programa / Estrategia del eje",
          "weight_percentage": 50,
          "quadrant": "PDI",
          "projects": [
            {{
              "description": "TEXTO EXACTO DEL PROYECTO ARTICULADO (se convertirá en Objetivo General sin alterar su redacción)",
              "alignment_pdi": "Referencia de código/programa en el PDI",
              "goal": "Meta oficial establecida en el documento para este proyecto",
              "indicator_description": "Indicador oficial del documento si existe",
              "responsible_suggested": "Dependencia o cargo responsable mencionado en el documento",
              "financial_budget": 0
            }}
          ]
        }}
      ]
    }}
  ]
}}

REGLAS INQUEBRANTABLES DE ETAPA 1:
1. Extrae TODOS los ejes estratégicos con su redacción EXACTA (ej. si el plan tiene 4 ejes, conserva los 4 nombres exactos).
2. Extrae TODOS los proyectos articulados del documento dentro de cada eje/estrategia (si hay 50+ proyectos, DEBEN aparecer los 50+ proyectos; NO agrupes ni omitas proyectos).
3. Nunca uses comillas dobles (") dentro de ningún valor de texto (usa comillas simples ')."""

        raw_s1 = call_ai(
            [{"role": "system", "content": stage1_system}, {"role": "user", "content": stage1_user}],
            max_tokens=32768,
            temperature=0.15,
            inst_id=inst_id
        )
        parsed_s1 = _safe_parse_pdi_json(raw_s1)
        raw_axes = parsed_s1.get('axes') or []
        if not raw_axes:
            return jsonify({'status': 'error', 'message': 'La IA no pudo identificar ejes estratégicos en el documento.'}), 422

        # =====================================================================
        # ETAPA 2: DESPLIEGUE ANALÍTICO EN PARALELO POR LOTES (MÁX 3 OE x MÁX 3 ACTIVIDADES SECUENCIALES)
        # =====================================================================
        pid_counter = 0
        batch_jobs = []  # (axis_name, list_of_project_dicts)
        BATCH_SIZE = 10

        for ax in raw_axes:
            ax_projects = []
            for st in (ax.get('strategies') or []):
                projs = st.get('projects') or st.get('general_objectives') or []
                st['_projects_norm'] = projs
                for p in projs:
                    if isinstance(p, dict):
                        p['_pid'] = f"p_{pid_counter}"
                        pid_counter += 1
                        ax_projects.append(p)
            for i in range(0, len(ax_projects), BATCH_SIZE):
                batch_jobs.append((ax.get('name', 'Eje Estratégico'), ax_projects[i:i + BATCH_SIZE]))

        all_deployments = {}
        if batch_jobs:
            max_workers = min(6, len(batch_jobs))
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                fut_map = {
                    executor.submit(_deploy_projects_batch_ai, ax_n, b_projs, anio_inicio, anio_fin, inst_id): (ax_n, b_projs)
                    for (ax_n, b_projs) in batch_jobs
                }
                for fut in as_completed(fut_map):
                    try:
                        res_map = fut.result()
                        if isinstance(res_map, dict):
                            all_deployments.update(res_map)
                    except Exception as fe:
                        print(f"[PDI Stage 2 Future Warning] {fe}")

        # Ensamblar árbol final exacto respetando límites: máx 3 OE por proyecto, máx 3 actividades secuenciales por OE
        final_axes = []
        plan_label_default = (parsed_s1.get('plan_meta') or {}).get('nombre_plan') or plan_name or source_filename
        for ax in raw_axes:
            clean_strats = []
            strats_raw = ax.get('strategies') or []
            eq_st_w = round(100.0 / len(strats_raw), 1) if strats_raw else 100.0
            for st in strats_raw:
                clean_gos = []
                for p in (st.get('_projects_norm') or []):
                    if not isinstance(p, dict):
                        continue
                    pid = p.get('_pid')
                    sos = all_deployments.get(pid) or _build_fallback_deployment_for_project(p, anio_inicio, anio_fin)
                    sos = sos[:3]
                    # Normalizar pesos de OE para que sumen 100
                    if sos and sum(float(x.get('weight_percentage') or 0) for x in sos) <= 0:
                        w_each = round(100.0 / len(sos), 1)
                        for x in sos:
                            x['weight_percentage'] = w_each
                    for x in sos:
                        x['activities'] = (x.get('activities') or [])[:3]
                    clean_gos.append({
                        "description": (p.get('description') or 'Proyecto Estratégico').strip(),
                        "alignment_pdi": (p.get('alignment_pdi') or plan_label_default).strip(),
                        "specific_objectives": sos
                    })
                if clean_gos:
                    clean_strats.append({
                        "description": (st.get('description') or 'Línea Estratégica').strip(),
                        "weight_percentage": float(st.get('weight_percentage') or eq_st_w),
                        "quadrant": (st.get('quadrant') or 'PDI').strip()[:20],
                        "general_objectives": clean_gos
                    })
            if clean_strats:
                final_axes.append({
                    "name": (ax.get('name') or 'Eje Estratégico').strip(),
                    "description": (ax.get('description') or '').strip(),
                    "strategies": clean_strats
                })

        final_axes = _hydrate_pdi_annual_goals(final_axes, anio_inicio, anio_fin)
        if not final_axes:
            return jsonify({'status': 'error', 'message': 'No se pudieron ensamblar ejes y proyectos del Plan de Desarrollo.'}), 422

        return jsonify({
            'status': 'success',
            'source_filename': source_filename,
            'plan_meta': parsed_s1.get('plan_meta') or {'nombre_plan': plan_name or source_filename, 'anio_inicio': anio_inicio, 'anio_fin': anio_fin},
            'axes': final_axes
        })
    except Exception as e:
        print(f"[Planning Import PDI Analyze Error] {e}")
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': str(e)}), 500


@planning_bp.route('/api/planning/import_pdi/commit', methods=['POST'])
@require_permission('planificacion')
def commit_pdi_plan():
    """Persiste por lotes (batch insert) toda la estructura del Plan de Desarrollo en Supabase y su control anual."""
    try:
        data = request.json or {}
        inst_id = get_active_inst_id(data.get('inst_id'))
        inherit_institutional = bool(data.get('inherit_institutional', True))
        program_id = 0 if inherit_institutional else safe_int(data.get('program_id'), 0)
        plan_meta = data.get('plan_meta') or {}
        axes = data.get('axes') or []

        if not axes:
            return jsonify({'status': 'error', 'message': 'No hay ejes para importar.'}), 400

        counts = {'axes': 0, 'strategies': 0, 'gen_objs': 0, 'spec_objs': 0, 'activities': 0}
        annual_map = _get_annual_track_map(inst_id)
        plan_label = plan_meta.get('nombre_plan') or 'Plan de Desarrollo'
        plan_start_yr = safe_int(plan_meta.get('anio_inicio'), datetime.now().year)
        plan_end_yr = safe_int(plan_meta.get('anio_fin'), plan_start_yr + 3)

        def _batch_insert(table_name, rows, chunk_size=80):
            inserted = []
            for i in range(0, len(rows), chunk_size):
                chunk = rows[i:i + chunk_size]
                res = db_execute(
                    lambda tn=table_name, ch=chunk: supabase.table(tn).insert(ch).execute(),
                    retries=3, label=f"pdi_batch_{table_name}_{i}"
                )
                inserted.extend(res.data or [])
            return inserted

        # 1. Resolver o crear Ejes
        existing_axes = db_execute(
            lambda: supabase.table('planning_axes').select('id, name').eq('inst_id', inst_id).execute(),
            retries=2, label="pdi_existing_axes"
        ).data or []
        axis_id_by_name = {a['name'].strip().lower(): a['id'] for a in existing_axes if a.get('name')}

        axes_to_create = []
        for ax in axes:
            nm = (ax.get('name') or 'Eje Estratégico').strip()
            if nm.lower() not in axis_id_by_name:
                axes_to_create.append({'inst_id': inst_id, 'name': nm, 'description': (ax.get('description') or '').strip()})
        if axes_to_create:
            created_ax = _batch_insert('planning_axes', axes_to_create)
            counts['axes'] = len(created_ax)
            for row in created_ax:
                axis_id_by_name[row['name'].strip().lower()] = row['id']

        # 2. Preparar e insertar Estrategias en lote
        strat_rows = []
        strat_refs = []
        for ax in axes:
            ax_id = axis_id_by_name.get((ax.get('name') or 'Eje Estratégico').strip().lower())
            if not ax_id:
                continue
            for st in (ax.get('strategies') or []):
                strat_rows.append({
                    'inst_id': inst_id,
                    'program_id': program_id,
                    'axis_id': ax_id,
                    'description': (st.get('description') or 'Estrategia').strip(),
                    'weight_percentage': float(st.get('weight_percentage') or 0),
                    'quadrant': (st.get('quadrant') or 'PDI').strip()[:20]
                })
                strat_refs.append(st)
        inserted_strats = _batch_insert('planning_strategies', strat_rows) if strat_rows else []
        counts['strategies'] = len(inserted_strats)

        # 3. Preparar e insertar Objetivos Generales (Proyectos) en lote
        go_rows = []
        go_refs = []
        for st_db, st_src in zip(inserted_strats, strat_refs):
            sid = st_db['id']
            for go in (st_src.get('general_objectives') or []):
                go_rows.append({
                    'strategy_id': sid,
                    'description': (go.get('description') or 'Objetivo General').strip(),
                    'alignment_pdi': (go.get('alignment_pdi') or plan_label).strip()
                })
                go_refs.append(go)
        inserted_gos = _batch_insert('planning_general_objectives', go_rows) if go_rows else []
        counts['gen_objs'] = len(inserted_gos)

        # 4. Preparar e insertar Objetivos Específicos (máx 3 por OG) en lote
        so_rows = []
        so_refs = []
        for go_db, go_src in zip(inserted_gos, go_refs):
            gid = go_db['id']
            for so in (go_src.get('specific_objectives') or [])[:3]:
                so_rows.append({
                    'general_objective_id': gid,
                    'description': (so.get('description') or 'Objetivo Específico').strip(),
                    'weight_percentage': float(so.get('weight_percentage') or 0),
                    'indicator_type': (so.get('indicator_type') or 'Porcentaje').strip(),
                    'indicator_description': (so.get('indicator_description') or '').strip()
                })
                so_refs.append(so)
        inserted_sos = _batch_insert('planning_specific_objectives', so_rows) if so_rows else []
        counts['spec_objs'] = len(inserted_sos)

        # 5. Preparar e insertar Actividades (máx 3 secuenciales por OE) en lote
        act_rows = []
        act_refs = []
        for so_db, so_src in zip(inserted_sos, so_refs):
            so_id = so_db['id']
            for act in (so_src.get('activities') or [])[:3]:
                try:
                    act_budget = float(act.get('financial_budget') or 0)
                except (TypeError, ValueError):
                    act_budget = 0.0
                act_rows.append({
                    'specific_objective_id': so_id,
                    'description': (act.get('description') or 'Actividad').strip(),
                    'start_date': act.get('start_date') or f"{plan_start_yr}-01-15",
                    'end_date': act.get('end_date') or f"{plan_end_yr}-12-15",
                    'goal': (act.get('goal') or '').strip(),
                    'responsible': (act.get('responsible') or '').strip(),
                    'financial_budget': act_budget,
                    'status': 'Pendiente'
                })
                act_refs.append(act)
        inserted_acts = _batch_insert('planning_activities', act_rows) if act_rows else []
        counts['activities'] = len(inserted_acts)

        # 6. Registrar seguimiento anual de metas en 1 sola escritura
        for act_db, act_src in zip(inserted_acts, act_refs):
            act_id = act_db['id']
            metas_anuales = act_src.get('metas_anuales') if isinstance(act_src.get('metas_anuales'), dict) else {}
            is_strat = bool(act_src.get('is_strategic', True))
            if is_strat or metas_anuales:
                try:
                    meta_num = float(act_src.get('meta_numerica') or 100)
                except (TypeError, ValueError):
                    meta_num = 100.0
                if not metas_anuales:
                    yrs = list(range(plan_start_yr, max(plan_start_yr, plan_end_yr) + 1))
                    per_yr = round(meta_num / len(yrs), 2) if yrs else meta_num
                    metas_anuales = {str(y): {'meta': per_yr, 'logrado': 0, 'observaciones': ''} for y in yrs}
                annual_map[f"act_{act_id}"] = _recompute_annual_entry({
                    'activity_id': act_id,
                    'plan_name': plan_label,
                    'is_strategic': is_strat,
                    'meta_total': meta_num,
                    'unidad': act_src.get('unidad') or '%',
                    'anio_inicio': plan_start_yr,
                    'anio_fin': plan_end_yr,
                    'metas_anuales': metas_anuales,
                    'updated_at': datetime.now().isoformat()
                })

        _save_annual_track_map(inst_id, annual_map)
        return jsonify({
            'status': 'success',
            'counts': counts,
            'message': f"Plan de Desarrollo integrado: {counts['axes']} ejes, {counts['strategies']} estrategias, {counts['gen_objs']} proyectos (obj. generales), {counts['spec_objs']} obj. específicos y {counts['activities']} actividades."
        })
    except Exception as e:
        print(f"[Planning Import PDI Commit Error] {e}")
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': str(e)}), 500


@planning_bp.route('/api/planning/annual_tracking', methods=['GET'])
@require_permission('planificacion')
def get_planning_annual_tracking():
    """Retorna el mapa de seguimiento anual de metas o una actividad específica."""
    try:
        inst_id = resolve_inst_id(request.args.get('inst_id'))
        act_id = request.args.get('activity_id')
        annual_map = _get_annual_track_map(inst_id)
        if act_id:
            entry = annual_map.get(f"act_{act_id}")
            return jsonify({'status': 'success', 'tracking': _recompute_annual_entry(entry) if entry else None})
        return jsonify({'status': 'success', 'tracking_map': annual_map})
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 500


@planning_bp.route('/api/planning/annual_tracking/save', methods=['POST'])
@require_permission('planificacion')
def save_planning_annual_tracking():
    """Guarda la evaluación anual de metas de una actividad estratégica y actualiza automáticamente su estado y completitud."""
    try:
        data = request.json or {}
        inst_id = get_active_inst_id(data.get('inst_id'))
        act_id = safe_int(data.get('activity_id'), 0)
        if not act_id:
            return jsonify({'status': 'error', 'message': 'activity_id requerido'}), 400

        annual_map = _get_annual_track_map(inst_id)
        entry = {
            'activity_id': act_id,
            'plan_name': data.get('plan_name') or 'Plan Estratégico',
            'is_strategic': bool(data.get('is_strategic', True)),
            'meta_total': float(data.get('meta_total') or 0),
            'unidad': (data.get('unidad') or '%').strip(),
            'anio_inicio': safe_int(data.get('anio_inicio'), datetime.now().year),
            'anio_fin': safe_int(data.get('anio_fin'), datetime.now().year),
            'metas_anuales': data.get('metas_anuales') or {},
            'evaluado_por': data.get('evaluado_por') or 'Usuario',
            'updated_at': datetime.now().isoformat()
        }
        entry = _recompute_annual_entry(entry)
        annual_map[f"act_{act_id}"] = entry
        _save_annual_track_map(inst_id, annual_map)

        # Actualizar automáticamente el estado de la actividad según su completitud real
        new_status = 'Completado' if entry['completitud_pct'] >= 100.0 else ('En Progreso' if entry['completitud_pct'] > 0 else 'Pendiente')
        try:
            db_execute(
                lambda: supabase.table('planning_activities').update({'status': new_status}).eq('id', act_id).execute(),
                retries=2, label=f"sync_act_status_{act_id}"
            )
        except Exception as st_e:
            print(f"[Annual Track] status sync warning: {st_e}")

        return jsonify({
            'status': 'success',
            'tracking': entry,
            'activity_status': new_status
        })
    except Exception as e:
        print(f"[Planning Annual Track Save Error] {e}")
        return jsonify({'status': 'error', 'message': str(e)}), 500

