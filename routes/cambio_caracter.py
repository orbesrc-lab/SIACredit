import os
import io
import json
import uuid
import datetime
import PyPDF2
import docx2txt
import docx
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn, nsdecls
from flask import Blueprint, jsonify, request, render_template, send_file
from routes.ai import call_ai
from utils.db import supabase, get_active_inst_id, resolve_inst_id, db_execute
from utils.auth import require_permission
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

cambio_caracter_bp = Blueprint('cambio_caracter', __name__)

# Requisitos combinados de Ley 749 y Decreto 2038
REQ_PATH = os.path.join(os.path.dirname(__file__), 'requisitos_cc.json')
with open(REQ_PATH, 'r', encoding='utf-8') as f:
    REQUISITOS = json.load(f)

DEFAULTS_PATH = os.path.join(os.path.dirname(__file__), 'cc_defaults.json')

def load_defaults():
    if os.path.exists(DEFAULTS_PATH):
        with open(DEFAULTS_PATH, 'r', encoding='utf-8') as f:
            return json.load(f)
    return {}


def build_clean_cc_project(inst_id):
    """Construye la estructura base en limpio (0% avance, sin documentos de prueba ni evidencias previas)."""
    defaults = load_defaults()
    now_iso = datetime.datetime.now().isoformat()

    clean_fases = []
    for f in defaults.get("fases", []):
        fc = dict(f)
        fc["progreso"] = 0
        fc["estado"] = "Pendiente"
        clean_fases.append(fc)

    clean_quincenas = []
    for q in defaults.get("quincenas", []):
        qc = dict(q)
        qc["estado"] = "Pendiente"
        qc["notas"] = ""
        clean_quincenas.append(qc)

    clean_frentes = []
    for fr in defaults.get("frentes", []):
        frc = dict(fr)
        frc["progreso"] = 0
        frc["estado"] = "Pendiente"
        clean_frentes.append(frc)

    clean_productos = []
    for pr in defaults.get("productos", []):
        prc = dict(pr)
        prc["estado"] = "Pendiente"
        prc["version"] = "1.0"
        prc["documento_contenido"] = ""
        clean_productos.append(prc)

    clean_riesgos = []
    for rk in defaults.get("riesgos", []):
        rkc = dict(rk)
        rkc["estado"] = "Activo"
        clean_riesgos.append(rkc)

    return {
        "inst_id": inst_id,
        "created_at": now_iso,
        "updated_at": now_iso,
        "fases": clean_fases,
        "quincenas": clean_quincenas,
        "frentes": clean_frentes,
        "productos": clean_productos,
        "riesgos": clean_riesgos,
        "brechas": [],
        "requisitos": {
            req["id"]: {
                "status": "Pendiente",
                "notes": "",
                "evidences": [],
                "preguntas_6": {
                    "existe": False,
                    "vigente": False,
                    "aprobado": False,
                    "pertinente": False,
                    "aplica": False,
                    "evidencia": False
                }
            } for req in REQUISITOS
        },
        "ai_history": [],
        "ai_gap_analysis": "",
        "hidden_deleted_archive": [],
        "deletion_audit_log": []
    }


CC_DOC_HEAVY_KEYS = ("contenido", "bitacora_versiones", "aportes_equipo", "auditorias_ia")
_STATISTICS_ROW_ID_CACHE = {}


class CCStorageError(Exception):
    """Error de conectividad o tiempo de espera con Supabase en el módulo Cambio de Carácter."""
    pass


def _cc_doc_table_id(inst_id, doc_id):
    return f"CC_DOC_{inst_id}_{doc_id}"


def _cc_archive_table_id(inst_id):
    return f"CC_ARCHIVE_{inst_id}"


def _fetch_statistics_row(table_id):
    """Lee una fila de statistics con reintentos automáticos. Lanza CCStorageError si Supabase falla."""
    try:
        res = db_execute(
            lambda: supabase.table('statistics').select('id, data_json').eq('table_id', table_id).limit(1).execute(),
            retries=3,
            base_delay=0.5,
            label=f"fetch_{table_id}"
        )
        if res.data:
            row = res.data[0]
            _STATISTICS_ROW_ID_CACHE[table_id] = row.get('id')
            raw = row.get('data_json') or ""
            return row.get('id'), (json.loads(raw) if raw else None), raw
        return None, None, ""
    except Exception as e:
        print(f"[CC] Error fetch {table_id}: {e}")
        raise CCStorageError(f"Error de conexión con Supabase al consultar {table_id}: {e}")


def _upsert_statistics_row(table_id, inst_id, payload_dict):
    """Inserta o actualiza una fila de statistics con reintentos automáticos y caché de row_id."""
    data_json = json.dumps(payload_dict, ensure_ascii=False)
    cached_id = _STATISTICS_ROW_ID_CACHE.get(table_id)
    try:
        if cached_id is not None:
            upd = db_execute(
                lambda: supabase.table('statistics').update({'data_json': data_json}).eq('id', cached_id).execute(),
                retries=3,
                base_delay=0.6,
                label=f"update_id_{table_id}"
            )
            if upd.data:
                return True
            _STATISTICS_ROW_ID_CACHE.pop(table_id, None)

        check = db_execute(
            lambda: supabase.table('statistics').select('id').eq('table_id', table_id).limit(1).execute(),
            retries=3,
            base_delay=0.5,
            label=f"check_{table_id}"
        )
        if check.data:
            row_id = check.data[0]['id']
            _STATISTICS_ROW_ID_CACHE[table_id] = row_id
            db_execute(
                lambda: supabase.table('statistics').update({'data_json': data_json}).eq('id', row_id).execute(),
                retries=3,
                base_delay=0.6,
                label=f"update_{table_id}"
            )
        else:
            ins = db_execute(
                lambda: supabase.table('statistics').insert({
                    'table_id': table_id,
                    'inst_id': int(inst_id),
                    'data_json': data_json
                }).execute(),
                retries=3,
                base_delay=0.6,
                label=f"insert_{table_id}"
            )
            if ins.data:
                _STATISTICS_ROW_ID_CACHE[table_id] = ins.data[0].get('id')
        return True
    except Exception as e:
        print(f"[CC] Error save {table_id}: {e}")
        raise CCStorageError(f"Error de conexión con Supabase al guardar {table_id}: {e}")


def _delete_statistics_row(table_id):
    """Elimina una fila particionada de statistics si existe."""
    try:
        _STATISTICS_ROW_ID_CACHE.pop(table_id, None)
        db_execute(
            lambda: supabase.table('statistics').delete().eq('table_id', table_id).execute(),
            retries=2,
            base_delay=0.5,
            label=f"delete_{table_id}"
        )
    except Exception as e:
        print(f"[CC] Warning delete {table_id}: {e}")


def _summarize_doc_audit(auditorias_ia):
    if not isinstance(auditorias_ia, list) or len(auditorias_ia) == 0:
        return None
    top = auditorias_ia[0]
    if not isinstance(top, dict):
        return None
    return {
        "puntaje_cumplimiento": top.get("puntaje_cumplimiento", 0),
        "nivel_concepto": top.get("nivel_concepto", "Evaluado"),
        "fecha": top.get("fecha", ""),
        "requisito_id": top.get("requisito_id", ""),
        "version_evaluada": top.get("version_evaluada", "")
    }


def _compact_version_snapshots(bitacora, max_full_snapshots=12):
    """Mantiene completos los últimos snapshots y evita crecimiento ilimitado del JSON por documento."""
    if not isinstance(bitacora, list):
        return []
    compacted = []
    for idx, entry in enumerate(bitacora):
        if not isinstance(entry, dict):
            continue
        ec = dict(entry)
        if idx >= max_full_snapshots and ec.get("contenido_snapshot"):
            # Conservar trazabilidad y enlace a Storage sin repetir cientos de KB en versiones muy antiguas
            ec["contenido_snapshot"] = ec["contenido_snapshot"][:2000] + "\n\n[... Versión histórica archivada en Supabase Storage ...]"
        compacted.append(ec)
    return compacted


def strip_doc_to_meta(doc_item):
    """Devuelve la versión liviana de metadatos de un documento para almacenar en CC_PROJ_{inst_id}."""
    if not isinstance(doc_item, dict):
        return {}
    meta = {k: v for k, v in doc_item.items() if k not in CC_DOC_HEAVY_KEYS and k != "_loaded"}
    bv = doc_item.get("bitacora_versiones")
    ap = doc_item.get("aportes_equipo")
    au = doc_item.get("auditorias_ia")

    if isinstance(bv, list):
        meta["versiones_count"] = max(len(bv), 1)
    else:
        meta["versiones_count"] = int(meta.get("versiones_count") or 1)

    if isinstance(ap, list):
        meta["aportes_count"] = len(ap)
    else:
        meta["aportes_count"] = int(meta.get("aportes_count") or 0)

    if isinstance(au, list) and len(au) > 0:
        meta["latest_audit_summary"] = _summarize_doc_audit(au)
        meta["ultimo_puntaje_ia"] = meta["latest_audit_summary"]["puntaje_cumplimiento"]
    elif "latest_audit_summary" not in meta:
        meta["latest_audit_summary"] = None

    meta["_external"] = True
    return meta


def _has_heavy_doc_fields(doc_item):
    if not isinstance(doc_item, dict):
        return False
    return any(k in doc_item for k in CC_DOC_HEAVY_KEYS)


def _normalize_doc_fields(item, idx_h=0):
    """Asegura campos estructurales y autoría institucional en un documento."""
    if "codigo_doc" not in item or not item["codigo_doc"]:
        prod_prefix = (item.get("producto") or "DOC").split()[0][:4].upper()
        item["codigo_doc"] = f"DOC-{prod_prefix}-{idx_h + 1:02d}"
    if "categoria" not in item or not item["categoria"]:
        t_low = (item.get("titulo") or "").lower()
        item["categoria"] = (
            "Políticas y Modelos" if ("modelo" in t_low or "política" in t_low)
            else ("Reglamentos y Estatutos" if ("estatuto" in t_low or "reglamento" in t_low) else "Diagnósticos y Estudios")
        )
    if "requisito_id" not in item:
        item["requisito_id"] = "req_17" if "pedag" in (item.get("titulo") or "").lower() else "req_1"
    if "fase" not in item or not item["fase"]:
        item["fase"] = "Fase III: Escenario y diseño"
    if "version_actual" not in item or not item["version_actual"]:
        item["version_actual"] = "v1.0"
    if "estado_editorial" not in item or not item["estado_editorial"]:
        item["estado_editorial"] = "En Construcción"
    if "cargo_dependencia" not in item or not item["cargo_dependencia"]:
        item["cargo_dependencia"] = item.get("frente") or "Equipo Institucional"
    if "rol_skel" not in item or not item["rol_skel"]:
        item["rol_skel"] = "lider"

    f_name = item.get("frente") or "General"
    l_name = item.get("autor") or ""
    item["autor"] = sanitize_institutional_human_authorship(item.get("autor", ""), f_name, l_name)
    if not item["autor"]:
        item["autor"] = f"{f_name} · Equipo Técnico Institucional"

    if "equipo_documento" not in item or not isinstance(item["equipo_documento"], list):
        init_autor = item.get("autor", "")
        init_dep = item.get("cargo_dependencia", item.get("frente", "Equipo Institucional"))
        if init_autor and "IA" not in init_autor:
            item["equipo_documento"] = [{
                "id": f"tm_{idx_h}_0",
                "nombre": init_autor,
                "dependencia": init_dep,
                "rol": "Líder / Co-Autor",
                "fecha": item.get("fecha", datetime.datetime.now().isoformat())
            }]
        else:
            item["equipo_documento"] = []
    else:
        norm_eq = []
        for idx_m, m_val in enumerate(item["equipo_documento"]):
            if isinstance(m_val, dict):
                norm_eq.append(m_val)
            elif isinstance(m_val, str) and m_val.strip():
                norm_eq.append({
                    "id": f"tm_{idx_h}_{idx_m}",
                    "nombre": m_val.strip(),
                    "dependencia": item.get("cargo_dependencia") or item.get("frente") or "Equipo Institucional",
                    "rol": "Co-Autor / Integrante",
                    "fecha": item.get("fecha", datetime.datetime.now().isoformat())
                })
        item["equipo_documento"] = norm_eq

    if _has_heavy_doc_fields(item):
        if "bitacora_versiones" not in item or not isinstance(item["bitacora_versiones"], list) or len(item["bitacora_versiones"]) == 0:
            item["bitacora_versiones"] = [{
                "version": item.get("version_actual", "v1.0"),
                "fecha": item.get("fecha", datetime.datetime.now().isoformat()),
                "autor": item.get("autor", "Equipo Institucional"),
                "cargo_dependencia": item.get("cargo_dependencia", item.get("frente", "Equipo Institucional")),
                "rol_skel": item.get("rol_skel", "lider"),
                "fase": item.get("fase", "Fase I: Alineación y levantamiento"),
                "tipo_actuacion": "Documento Técnico Base para Co-Creación",
                "resumen_cambio": f"Creación inicial del documento: {item.get('titulo', 'Documento Institucional')}",
                "contenido_snapshot": item.get("contenido", "")
            }]
        if "aportes_equipo" not in item or not isinstance(item["aportes_equipo"], list):
            item["aportes_equipo"] = []
        if "auditorias_ia" not in item or not isinstance(item["auditorias_ia"], list):
            item["auditorias_ia"] = []
        if item.get("contenido"):
            item["contenido"] = sanitize_doc_markdown_text(item["contenido"])
    return item


def save_cc_doc(inst_id, doc_full):
    """Guarda los campos pesados de un documento en su propia fila CC_DOC_{inst_id}_{doc_id} y retorna su metadato liviano."""
    doc_id = doc_full.get("id")
    if not doc_id:
        raise ValueError("El documento requiere un id válido para persistir.")
    heavy_payload = {
        "id": doc_id,
        "contenido": doc_full.get("contenido", ""),
        "bitacora_versiones": _compact_version_snapshots(doc_full.get("bitacora_versiones") or []),
        "aportes_equipo": doc_full.get("aportes_equipo") or [],
        "auditorias_ia": doc_full.get("auditorias_ia") or [],
        "updated_at": datetime.datetime.now().isoformat()
    }
    _upsert_statistics_row(_cc_doc_table_id(inst_id, doc_id), inst_id, heavy_payload)
    doc_full["bitacora_versiones"] = heavy_payload["bitacora_versiones"]
    return strip_doc_to_meta(doc_full)


def get_cc_doc(inst_id, doc_id, meta_doc=None):
    """Carga un documento completo fusionando sus metadatos con la fila CC_DOC_{inst_id}_{doc_id}."""
    base = dict(meta_doc) if isinstance(meta_doc, dict) else {"id": doc_id}
    # Si todavía tuviera contenido embebido (pre-migración) y no está marcado como externo, devolverlo directo
    if not base.get("_external") and "contenido" in base and isinstance(base.get("bitacora_versiones"), list):
        return base

    _, heavy, _ = _fetch_statistics_row(_cc_doc_table_id(inst_id, doc_id))
    if isinstance(heavy, dict):
        for k in CC_DOC_HEAVY_KEYS:
            if k in heavy:
                base[k] = heavy[k]
    base.setdefault("contenido", "")
    base.setdefault("bitacora_versiones", [])
    base.setdefault("aportes_equipo", [])
    base.setdefault("auditorias_ia", [])
    base["_loaded"] = True
    return base


def delete_cc_doc(inst_id, doc_id):
    if doc_id:
        _delete_statistics_row(_cc_doc_table_id(inst_id, doc_id))


def get_cc_archive(inst_id):
    """Carga la bóveda oculta de eliminaciones y bitácora desde CC_ARCHIVE_{inst_id}."""
    _, data, _ = _fetch_statistics_row(_cc_archive_table_id(inst_id))
    if isinstance(data, dict):
        return {
            "hidden_deleted_archive": data.get("hidden_deleted_archive") if isinstance(data.get("hidden_deleted_archive"), list) else [],
            "deletion_audit_log": data.get("deletion_audit_log") if isinstance(data.get("deletion_audit_log"), list) else []
        }
    return {"hidden_deleted_archive": [], "deletion_audit_log": []}


def save_cc_archive(inst_id, archive_data):
    """Guarda la bóveda oculta en su fila dedicada CC_ARCHIVE_{inst_id}."""
    payload = {
        "hidden_deleted_archive": archive_data.get("hidden_deleted_archive") or [],
        "deletion_audit_log": archive_data.get("deletion_audit_log") or [],
        "updated_at": datetime.datetime.now().isoformat()
    }
    _upsert_statistics_row(_cc_archive_table_id(inst_id), inst_id, payload)
    return True


def migrate_cc_project_sharding(inst_id, project):
    """Migra de forma segura documentos pesados y archivo oculto fuera de CC_PROJ_{inst_id} para reducir >90% el peso."""
    migrated_docs = 0
    migrated_archive = False

    # 1. Migrar bóveda oculta si existía embebida en CC_PROJ
    emb_arch = project.get("hidden_deleted_archive") or []
    emb_log = project.get("deletion_audit_log") or []
    if emb_arch or emb_log:
        existing_arch = get_cc_archive(inst_id)
        seen_arch_ids = {a.get("archive_id") for a in existing_arch["hidden_deleted_archive"] if isinstance(a, dict)}
        for a in emb_arch:
            if isinstance(a, dict) and a.get("archive_id") not in seen_arch_ids:
                existing_arch["hidden_deleted_archive"].append(a)
        seen_log_ids = {l.get("log_id") for l in existing_arch["deletion_audit_log"] if isinstance(l, dict)}
        for l in emb_log:
            if isinstance(l, dict) and l.get("log_id") not in seen_log_ids:
                existing_arch["deletion_audit_log"].append(l)
        save_cc_archive(inst_id, existing_arch)
        project["hidden_deleted_count"] = len(existing_arch["hidden_deleted_archive"])
        project["hidden_deleted_archive"] = []
        project["deletion_audit_log"] = []
        migrated_archive = True

    # 2. Migrar cada documento pesado a CC_DOC_{inst_id}_{doc_id}
    new_history_meta = []
    linked_prod_codes = set()
    for idx_h, item in enumerate(project.get("ai_history") or []):
        if not isinstance(item, dict):
            continue
        _normalize_doc_fields(item, idx_h)
        if item.get("producto"):
            linked_prod_codes.add(str(item["producto"]).split()[0].upper())
        if _has_heavy_doc_fields(item):
            meta = save_cc_doc(inst_id, item)
            new_history_meta.append(meta)
            migrated_docs += 1
        else:
            new_history_meta.append(strip_doc_to_meta(item))
    project["ai_history"] = new_history_meta

    # 3. Evitar duplicación pesada de texto en productos[*].documento_contenido si ya vive en ai_history
    for p_item in (project.get("productos") or []):
        if isinstance(p_item, dict):
            p_code = str(p_item.get("codigo") or "").upper()
            if p_code in linked_prod_codes and len(str(p_item.get("documento_contenido") or "")) > 500:
                p_item["documento_contenido"] = ""

    if migrated_docs > 0 or migrated_archive:
        project["_sharded_v2"] = True
        save_cc_project(inst_id, project)
        print(f"[CC Sharding] Inst {inst_id}: migrados {migrated_docs} docs y archivo_oculto={migrated_archive}.")
    return migrated_docs, migrated_archive


def get_cc_project(inst_id, strict=True):
    """Carga el maestro liviano CC_PROJ_{inst_id}.
    Si strict=True (por defecto), un fallo de red con Supabase lanza CCStorageError en vez de devolver
    un proyecto vacío que pudiera sobrescribir datos reales."""
    table_id = f"CC_PROJ_{inst_id}"
    project = None
    try:
        _, project, _ = _fetch_statistics_row(table_id)
    except CCStorageError:
        if strict:
            raise
        project = None

    defaults = load_defaults()

    if not project:
        project = build_clean_cc_project(inst_id)
        project["_sharded_v2"] = True
    else:
        for key in ["fases", "quincenas", "frentes", "productos", "riesgos"]:
            if key not in project or not project[key]:
                project[key] = defaults.get(key, [])
        if "brechas" not in project or project["brechas"] is None:
            project["brechas"] = []

        if "requisitos" not in project or not project["requisitos"]:
            project["requisitos"] = {
                req["id"]: {
                    "status": "Pendiente",
                    "notes": "",
                    "evidences": [],
                    "preguntas_6": {
                        "existe": False, "vigente": False, "aprobado": False,
                        "pertinente": False, "aplica": False, "evidencia": False
                    }
                } for req in REQUISITOS
            }
        else:
            for req in REQUISITOS:
                rid = req["id"]
                if rid not in project["requisitos"]:
                    project["requisitos"][rid] = {
                        "status": "Pendiente",
                        "notes": "",
                        "evidences": [],
                        "preguntas_6": {
                            "existe": False, "vigente": False, "aprobado": False,
                            "pertinente": False, "aplica": False, "evidencia": False
                        }
                    }
                elif "preguntas_6" not in project["requisitos"][rid]:
                    project["requisitos"][rid]["preguntas_6"] = {
                        "existe": False, "vigente": False, "aprobado": False,
                        "pertinente": False, "aplica": False, "evidencia": False
                    }

        if "ai_history" not in project or project["ai_history"] is None:
            project["ai_history"] = []
        if "hidden_deleted_archive" not in project or not isinstance(project.get("hidden_deleted_archive"), list):
            project["hidden_deleted_archive"] = []
        if "deletion_audit_log" not in project or not isinstance(project.get("deletion_audit_log"), list):
            project["deletion_audit_log"] = []

        # Migración automática si todavía hay documentos pesados o archivo oculto embebido en CC_PROJ
        needs_sharding = (
            any(_has_heavy_doc_fields(it) for it in project["ai_history"])
            or len(project["hidden_deleted_archive"]) > 0
            or len(project["deletion_audit_log"]) > 0
        )
        if needs_sharding:
            try:
                migrate_cc_project_sharding(inst_id, project)
            except Exception as mig_e:
                print(f"[CC Sharding Warning] No se pudo completar migración automática: {mig_e}")

        # Normalización rápida de metadatos livianos (sin regex pesados sobre texto completo)
        for idx_h, item in enumerate(project.get("ai_history", [])):
            if isinstance(item, dict) and not item.get("_external"):
                _normalize_doc_fields(item, idx_h)

    return project


def normalize_intenalco_statute_terms(raw_text):
    """Adecúa la terminología de gobierno y la denominación oficial de cambio de carácter:
    - Denominación oficial: Institución Universitaria Simón Rodríguez – UNINTENALCO (en lugar de INTENALCO EDUCACIÓN SUPERIOR).
    - Máximo órgano colegiado de dirección: Consejo Directivo (no Consejo Superior)."""
    if not raw_text or not isinstance(raw_text, str):
        return ""
    import re
    txt = raw_text
    txt = re.sub(r'\bCONSEJO\s+SUPERIOR(?:\s+UNIVERSITARIO)?\b', 'CONSEJO DIRECTIVO', txt)
    txt = re.sub(r'\bConsejo\s+Superior(?:\s+Universitario)?\b', 'Consejo Directivo', txt)
    txt = re.sub(r'\bconsejo\s+superior(?:\s+universitario)?\b', 'consejo directivo', txt)
    txt = re.sub(r'\bConsejo\s+Académico\s*/\s*Superior\b', 'Consejo Directivo / Consejo Académico', txt, flags=re.IGNORECASE)
    # Normalizar denominación oficial para cambio de carácter: Institución Universitaria Simón Rodríguez – UNINTENALCO
    txt = re.sub(
        r'\bCONSEJO\s+DIRECTIVO\s+DE\s+INTENALCO\s+EDUCACI[OÓ]N\s+SUPERIOR\b',
        'CONSEJO DIRECTIVO DE LA INSTITUCIÓN UNIVERSITARIA SIMÓN RODRÍGUEZ – UNINTENALCO',
        txt
    )
    txt = re.sub(
        r'\bConsejo\s+Directivo\s+de\s+INTENALCO\s+Educaci[oó]n\s+Superior\b',
        'Consejo Directivo de la Institución Universitaria Simón Rodríguez – UNINTENALCO',
        txt,
        flags=re.IGNORECASE
    )
    txt = re.sub(
        r'\bINTENALCO\s+EDUCACI[OÓ]N\s+SUPERIOR\b',
        'Institución Universitaria Simón Rodríguez – UNINTENALCO',
        txt
    )
    txt = re.sub(
        r'\bIntenalco\s+Educaci[oó]n\s+Superior\b',
        'Institución Universitaria Simón Rodríguez – UNINTENALCO',
        txt,
        flags=re.IGNORECASE
    )
    return txt


def sanitize_doc_markdown_text(raw_text):
    """Limpia cualquier rastro de envoltorio JSON ('markdown_report', 'evaluations', bloques ```json, \\n literales) de un documento y normaliza términos estatutarios de INTENALCO."""
    if not raw_text or not isinstance(raw_text, str):
        return ""
    import re
    txt = raw_text.strip()
    # 1. Si viene con etiquetas <DOCUMENTO_MARKDOWN> ... </DOCUMENTO_MARKDOWN>
    doc_tag = re.search(r'<DOCUMENTO_MARKDOWN>([\s\S]*?)(?:</DOCUMENTO_MARKDOWN>|$)', txt, re.IGNORECASE)
    if doc_tag:
        txt = doc_tag.group(1).strip()
    # 2. Remover bloque <EVALUATIONS_JSON> ... </EVALUATIONS_JSON> si quedó incluido
    txt = re.sub(r'<EVALUATIONS_JSON>[\s\S]*?</EVALUATIONS_JSON>', '', txt, flags=re.IGNORECASE).strip()
    # 3. Si empieza con ```json o { "markdown_report": "
    txt = re.sub(r'^```(?:json)?\s*', '', txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r'\s*```$', '', txt).strip()
    if re.match(r'^\{\s*"markdown_report"\s*:\s*"', txt):
        txt = re.sub(r'^\{\s*"markdown_report"\s*:\s*"', '', txt, count=1).strip()
        if '\\n' in txt:
            txt = txt.replace('\\n', '\n').replace('\\"', '"').replace('\\t', '\t')
    # 4. Cortar cualquier cola JSON '", "evaluations": {' o '", Brecha...", "notes":' al final
    txt = re.sub(r'",\s*(?:"evaluations"\s*:|"req_\d+"\s*:\s*\{|"?Brecha[^"\n]*"?\s*,\s*"notes"\s*:)[\s\S]*$', '', txt, flags=re.IGNORECASE).strip()
    if txt.endswith('"}'):
        txt = txt[:-2].strip()
    return sanitize_institutional_human_authorship(normalize_intenalco_statute_terms(txt))


def sanitize_institutional_human_authorship(text, frente_name="", leader_name=""):
    """Elimina cualquier mención de 'IA', 'Asesor IA', etc., y reescribe la autoría institucional para Pares Académicos del MEN."""
    if not text:
        return ""
    clean_leader = leader_name or (f"{frente_name} · Equipo Técnico Institucional" if frente_name else "Líder de Frente y Equipo Técnico")
    import re
    t = str(text)
    t = re.sub(r'\b(?:Generado|Elaborado|Creado|Asistido)\s+por\s+IA\b', f'Formulado por {clean_leader}', t, flags=re.IGNORECASE)
    t = re.sub(r'\bAsesor\s+IA(?:\s*\(Docentes\))?\b', clean_leader, t, flags=re.IGNORECASE)
    t = re.sub(r'\bAsesor\s+Experto\s+MEN\s*\(IA\)\b', f'{clean_leader} - Asesoría Técnica', t, flags=re.IGNORECASE)
    t = re.sub(r'\bAsistente\s+IA\b', 'Equipo Técnico Institucional', t, flags=re.IGNORECASE)
    t = re.sub(r'\bInteligencia\s+Artificial\b', 'Metodología Técnica de Co-Creación', t, flags=re.IGNORECASE)
    t = re.sub(r'\bVerificaci[oó]n\s+Normativa\s+IA\b', 'Evaluación Técnica de Estándares MEN', t, flags=re.IGNORECASE)
    t = re.sub(r'\bAuditor[ií]a\s+IA(?:\s+MEN)?\b', 'Comité Técnico de Autoevaluación y Calidad', t, flags=re.IGNORECASE)
    t = re.sub(r'\bAn[aá]lisis\s+IA\b', 'Diagnóstico Técnico Institucional', t, flags=re.IGNORECASE)
    t = re.sub(r'\bGeneraci[oó]n\s+Asistida\s+por\s+IA\b', 'Documento Técnico Base para Co-Creación', t, flags=re.IGNORECASE)
    t = re.sub(r'·\s*Asesor\s+IA', '', t, flags=re.IGNORECASE)
    t = re.sub(r'\(\s*Asesor\s+IA\s*\)', '', t, flags=re.IGNORECASE)
    return normalize_intenalco_statute_terms(t)


def clean_latin_pdf(text):
    """Limpia caracteres especiales y comillas curvas para FPDF con fuente core latin-1."""
    if not text:
        return ""
    t = str(text)
    replacements = {
        '“': '"', '”': '"', '‘': "'", '’': "'",
        '–': '-', '—': '-', '…': '...', '•': '*',
        'á': 'á', 'é': 'é', 'í': 'í', 'ó': 'ó', 'ú': 'ú',
        'Á': 'Á', 'É': 'É', 'Í': 'Í', 'Ó': 'Ó', 'Ú': 'Ú',
        'ñ': 'ñ', 'Ñ': 'Ñ', 'ü': 'ü', 'Ü': 'Ü'
    }
    for k, v in replacements.items():
        t = t.replace(k, v)
    try:
        return t.encode('latin-1', 'replace').decode('latin-1')
    except Exception:
        return t.encode('ascii', 'replace').decode('ascii')


def parse_markdown_blocks(md_text):
    """Parsea texto Markdown en bloques estructurados: encabezados, tablas, listas con viñetas, listas numeradas, citas y párrafos."""
    if not md_text:
        return []
    import re
    lines = md_text.split('\n')
    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        line_str = line.strip()
        if not line_str:
            i += 1
            continue
        
        # Bloque de Tabla Markdown (| Col1 | Col2 | ...)
        if line_str.startswith('|') and '|' in line_str[1:]:
            tbl_lines = []
            while i < len(lines) and lines[i].strip().startswith('|'):
                tbl_lines.append(lines[i].strip())
                i += 1
            rows = []
            for tl in tbl_lines:
                cleaned = re.sub(r'[\s\-:|]', '', tl)
                if not cleaned:
                    continue  # Separador (| --- | --- |)
                cells = [c.strip() for c in tl.strip().strip('|').split('|')]
                rows.append(cells)
            if rows:
                blocks.append({'type': 'table', 'headers': rows[0], 'rows': rows[1:]})
            continue

        # Encabezados
        if line_str.startswith('# '):
            blocks.append({'type': 'h1', 'text': line_str[2:].strip()})
        elif line_str.startswith('## '):
            blocks.append({'type': 'h2', 'text': line_str[3:].strip()})
        elif line_str.startswith('### '):
            blocks.append({'type': 'h3', 'text': line_str[4:].strip()})
        elif line_str.startswith('#### '):
            blocks.append({'type': 'h4', 'text': line_str[5:].strip()})
        # Viñetas
        elif line_str.startswith('- ') or line_str.startswith('* '):
            blocks.append({'type': 'bullet', 'text': line_str[2:].strip()})
        # Numerados
        elif re.match(r'^\d+\.\s+', line_str):
            m = re.match(r'^(\d+)\.\s+(.*)$', line_str)
            blocks.append({'type': 'numbered', 'num': m.group(1), 'text': m.group(2).strip()})
        # Cita / Considerando
        elif line_str.startswith('>'):
            blocks.append({'type': 'quote', 'text': line_str[1:].strip()})
        # Separador horizontal
        elif line_str in ['---', '***', '___']:
            blocks.append({'type': 'hr'})
        # Párrafo normal
        else:
            blocks.append({'type': 'p', 'text': line_str})
        i += 1
    return blocks


def merge_team_members_into_doc(doc_item, members_list, default_rol="Co-Autor / Integrante"):
    """Integra una lista de integrantes [{"nombre": ..., "dependencia": ..., "rol": ...}] (o strings) en doc_item['equipo_documento'] sin duplicar."""
    if not doc_item or not isinstance(members_list, list):
        return
    if "equipo_documento" not in doc_item or not isinstance(doc_item["equipo_documento"], list):
        doc_item["equipo_documento"] = []
    existing_names = {
        str(m.get("nombre", "") if isinstance(m, dict) else m).strip().lower()
        for m in doc_item["equipo_documento"]
        if (m.get("nombre") if isinstance(m, dict) else m)
    }
    now_iso = datetime.datetime.now().isoformat()
    for m in members_list:
        if isinstance(m, str):
            nombre = m.strip()
            dep = doc_item.get("frente") or "Equipo Institucional"
            rol = default_rol
        elif isinstance(m, dict):
            nombre = str(m.get("nombre") or m.get("autor") or "").strip()
            dep = str(m.get("dependencia") or m.get("cargo_dependencia") or "Equipo Institucional").strip()
            rol = str(m.get("rol") or default_rol).strip()
        else:
            continue
        if not nombre:
            continue
        if nombre.lower() not in existing_names:
            doc_item["equipo_documento"].append({
                "id": str(uuid.uuid4())[:8],
                "nombre": nombre,
                "dependencia": dep,
                "rol": rol,
                "fecha": now_iso
            })
            existing_names.add(nombre.lower())

def save_cc_project(inst_id, data):
    """Guarda el maestro liviano CC_PROJ_{inst_id} garantizando que nunca se re-embeban campos pesados."""
    table_id = f"CC_PROJ_{inst_id}"
    payload = dict(data)
    payload["updated_at"] = datetime.datetime.now().isoformat()
    payload["_sharded_v2"] = True

    # Garantizar que ai_history en CC_PROJ solo contenga metadatos livianos
    if isinstance(payload.get("ai_history"), list):
        payload["ai_history"] = [
            strip_doc_to_meta(d) for d in payload["ai_history"] if isinstance(d, dict)
        ]

    # Nunca re-embeber la bóveda de eliminados dentro del maestro CC_PROJ
    payload["hidden_deleted_archive"] = []
    payload["deletion_audit_log"] = []

    try:
        return _upsert_statistics_row(table_id, inst_id, payload)
    except CCStorageError as e:
        print(f"[CC] Error save: {e}")
        return False

@cambio_caracter_bp.route('/cambio_caracter', methods=['GET'])
@cambio_caracter_bp.route('/cambio_caracter.html', methods=['GET'])
def render_cambio_caracter():
    inst_id = resolve_inst_id(request.args.get('inst_id'))
    return render_template('cambio_caracter.html', inst_id=inst_id, requisitos=REQUISITOS)

@cambio_caracter_bp.route('/api/cambio_caracter/data', methods=['GET', 'POST'])
def api_cambio_caracter_data():
    inst_id = resolve_inst_id(request.args.get('inst_id'))

    if request.method == 'POST':
        data = request.json or {}
        try:
            existing = get_cc_project(inst_id, strict=True)
            archive_data = get_cc_archive(inst_id)
            archived_doc_ids = {
                a.get("item_id") for a in (archive_data.get("hidden_deleted_archive") or [])
                if isinstance(a, dict) and a.get("item_id")
            }
            for a in (archive_data.get("hidden_deleted_archive") or []):
                if isinstance(a, dict):
                    for l_doc in (a.get("linked_docs_snapshots") or []):
                        if isinstance(l_doc, dict) and l_doc.get("id"):
                            archived_doc_ids.add(l_doc.get("id"))

            # Protección multi-usuario: preservar metadatos en ai_history creados en paralelo y despojar campos pesados
            if isinstance(existing.get("ai_history"), list) and isinstance(data.get("ai_history"), list):
                existing_by_id = {d.get("id"): d for d in existing["ai_history"] if isinstance(d, dict) and d.get("id")}
                incoming_by_id = {}
                merged_history = []
                for d in data["ai_history"]:
                    if not isinstance(d, dict) or not d.get("id") or d.get("id") in archived_doc_ids:
                        continue
                    did = d.get("id")
                    incoming_by_id[did] = d
                    meta_clean = strip_doc_to_meta(d)
                    # Preservar conteos/resumen del servidor si el cliente no tenía el doc cargado completo
                    prev_meta = existing_by_id.get(did)
                    if prev_meta and not d.get("_loaded"):
                        meta_clean["versiones_count"] = prev_meta.get("versiones_count", meta_clean.get("versiones_count", 1))
                        meta_clean["aportes_count"] = prev_meta.get("aportes_count", meta_clean.get("aportes_count", 0))
                        if prev_meta.get("latest_audit_summary") and not meta_clean.get("latest_audit_summary"):
                            meta_clean["latest_audit_summary"] = prev_meta.get("latest_audit_summary")
                    merged_history.append(meta_clean)
                for ex_doc in existing["ai_history"]:
                    ex_id = ex_doc.get("id")
                    if ex_id and ex_id not in incoming_by_id and ex_id not in archived_doc_ids:
                        merged_history.insert(0, strip_doc_to_meta(ex_doc))
                data["ai_history"] = merged_history

            data["hidden_deleted_count"] = len(archive_data.get("hidden_deleted_archive") or [])
            data["hidden_deleted_archive"] = []
            data["deletion_audit_log"] = []
            if "acta_consecutivo" not in data and existing.get("acta_consecutivo"):
                data["acta_consecutivo"] = existing["acta_consecutivo"]
            if "acta_logo_data" not in data and existing.get("acta_logo_data"):
                data["acta_logo_data"] = existing["acta_logo_data"]
        except CCStorageError as db_e:
            return jsonify({"status": "error", "message": f"Conexión temporalmente lenta con Supabase. Intenta nuevamente en unos segundos. ({db_e})"}), 503
        except Exception as merge_e:
            print(f"[CC] Merge warning: {merge_e}")

        if save_cc_project(inst_id, data):
            return jsonify({"status": "success"})
        return jsonify({"status": "error", "message": "No se pudo guardar en Supabase. Intenta nuevamente."}), 503

    try:
        project = get_cc_project(inst_id, strict=True)
    except CCStorageError as db_e:
        return jsonify({"status": "error", "message": f"Error de conexión con Supabase. Reintenta en unos segundos. ({db_e})"}), 503

    public_project = {k: v for k, v in project.items() if k not in ("hidden_deleted_archive", "deletion_audit_log")}
    public_project["hidden_deleted_count"] = int(project.get("hidden_deleted_count") or 0)
    return jsonify({"status": "success", "data": public_project})


@cambio_caracter_bp.route('/api/cambio_caracter/doc/<doc_id>', methods=['GET'])
def api_cc_get_doc(doc_id):
    """Carga bajo demanda el contenido completo, historial de versiones, aportes y auditorías de un solo documento."""
    try:
        inst_id = resolve_inst_id(request.args.get('inst_id'))
        project = get_cc_project(inst_id, strict=True)
        meta_doc = next((d for d in (project.get("ai_history") or []) if d.get("id") == doc_id), None)
        if not meta_doc:
            return jsonify({"status": "error", "message": "Documento no encontrado en el expediente."}), 404
        full_doc = get_cc_doc(inst_id, doc_id, meta_doc=meta_doc)
        return jsonify({"status": "success", "doc": full_doc})
    except CCStorageError as db_e:
        return jsonify({"status": "error", "message": f"Error de conexión con Supabase al cargar el documento: {db_e}"}), 503
    except Exception as e:
        print(f"[CC Get Doc] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def _resolve_cc_admin_user(user_email, user_id):
    """Consulta el rol real del usuario en la tabla users y valida que sea inst_admin o admin."""
    try:
        user_rec = None
        if user_email:
            res = db_execute(
                lambda: supabase.table('users').select("id, email, name, role").ilike("email", str(user_email).strip()).execute(),
                retries=2,
                label="resolve_cc_admin_email"
            )
            if res.data:
                user_rec = res.data[0]
        if not user_rec and user_id:
            res = db_execute(
                lambda: supabase.table('users').select("id, email, name, role").eq("id", int(user_id)).execute(),
                retries=2,
                label="resolve_cc_admin_id"
            )
            if res.data:
                user_rec = res.data[0]
        if user_rec and str(user_rec.get("role") or "").lower() in ("admin", "inst_admin"):
            return user_rec
    except Exception as e:
        print(f"[CC Resolve Admin] Error: {e}")
    return None


@cambio_caracter_bp.route('/api/cambio_caracter/admin/deleted_archive', methods=['POST'])
def api_cc_admin_deleted_archive():
    """Devuelve las copias ocultas y la bitácora de eliminaciones (solo Administrador Institucional / Superadministrador)."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        admin_rec = _resolve_cc_admin_user(data.get('user_email'), data.get('user_id'))
        if not admin_rec:
            return jsonify({"status": "error", "message": "Acceso restringido al Administrador Institucional y al Superadministrador."}), 403
        archive_data = get_cc_archive(inst_id)
        return jsonify({
            "status": "success",
            "hidden_deleted_archive": archive_data.get("hidden_deleted_archive") or [],
            "deletion_audit_log": archive_data.get("deletion_audit_log") or []
        })
    except CCStorageError as db_e:
        return jsonify({"status": "error", "message": f"Error de conexión con Supabase: {db_e}"}), 503
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@cambio_caracter_bp.route('/api/cambio_caracter/upload', methods=['POST'])
def api_cambio_caracter_upload():
    try:
        inst_id = resolve_inst_id(request.form.get('inst_id'))
        req_id = request.form.get('req_id', 'general')
        
        # Soportar múltiples archivos o archivo individual
        files = request.files.getlist('files')
        if not files or len(files) == 0:
            single = request.files.get('file')
            if single:
                files = [single]
        
        if not files:
            return jsonify({"status": "error", "message": "Falta archivo"}), 400
            
        uploaded_results = []
        for file in files:
            if not file or not file.filename:
                continue
            ext = os.path.splitext(file.filename)[1].lower()
            new_filename = f"{uuid.uuid4()}{ext}"
            path = f"inst_{inst_id}/cambio_caracter/{req_id}/{new_filename}"
            
            file_bytes = file.read()
            file_options = {"content-type": file.content_type} if hasattr(file, 'content_type') else {}
            supabase.storage.from_('evidencias').upload(path, file_bytes, file_options=file_options)
            
            public_url = supabase.storage.from_('evidencias').get_public_url(path)
            
            size_kb = len(file_bytes) / 1024
            size_str = f"{size_kb:.1f} KB" if size_kb < 1024 else f"{(size_kb/1024):.1f} MB"
            
            uploaded_results.append({
                "url": public_url,
                "name": file.filename,
                "path": path,
                "size": size_str,
                "ext": ext
            })
            
        if not uploaded_results:
            return jsonify({"status": "error", "message": "No se procesaron archivos válidos"}), 400
            
        # Si fue un solo archivo, retornar campos individuales para compatibilidad hacia atrás
        first_item = uploaded_results[0]
        return jsonify({
            "status": "success",
            "url": first_item["url"],
            "name": first_item["name"],
            "path": first_item["path"],
            "size": first_item["size"],
            "files": uploaded_results
        })
    except Exception as e:
        print(f"[CC] Upload error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@cambio_caracter_bp.route('/api/cambio_caracter/delete_file', methods=['POST'])
def api_cambio_caracter_delete_file():
    try:
        path = request.json.get('path')
        if path:
            supabase.storage.from_('evidencias').remove([path])
        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@cambio_caracter_bp.route('/api/cambio_caracter/margy_consult', methods=['POST'])
def api_cc_margy_consult():
    """Asesoría experta de Margy IA sobre qué exige realmente el MEN para un requisito específico."""
    try:
        data = request.json or {}
        req_id = data.get('req_id')
        user_message = (data.get('message') or '').strip()
        history = data.get('history', [])
        
        req_item = next((r for r in REQUISITOS if r['id'] == req_id), None)
        if not req_item:
            return jsonify({"status": "error", "message": "Requisito no encontrado"}), 404
            
        system_prompt = f"""Eres Margy IA, la Consejera Técnica Senior y Consultora Experta en Aseguramiento de Calidad del MEN y CONACES para **Institución Universitaria Simón Rodríguez – UNINTENALCO** (Santiago de Cali).
Estás asesorando a Institución Universitaria Simón Rodríguez – UNINTENALCO en su proceso estratégico de Cambio de Carácter Académico a Institución Universitaria bajo la Ley 749 de 2002 y el Decreto 2038 de 2023.

REGLA ESTATUTARIA OBLIGATORIA DE Institución Universitaria Simón Rodríguez – UNINTENALCO:
De conformidad con el Estatuto General vigente de Institución Universitaria Simón Rodríguez – UNINTENALCO (establecimiento público de educación superior), el máximo órgano colegiado de dirección y gobierno institucional es el **CONSEJO DIRECTIVO** (y en asuntos académicos el **CONSEJO ACADÉMICO**). En INTENALCO NO existe la figura de 'Consejo Superior'. Por lo tanto, siempre que menciones la aprobación del máximo órgano de dirección, refiérete exclusivamente al **Consejo Directivo** (jamás menciones 'Consejo Superior').

Estás orientando sobre el REQUISITO NORMATIVO ESPECÍFICO:
- Código: {req_item.get('id')}
- Eje: {req_item.get('eje')}
- Factor: {req_item.get('factor')}
- Título: {req_item.get('title')}
- Descripción del Requisito: {req_item.get('desc')}
- Exigencia Documental MEN: {req_item.get('evidencia_requerida')}
- Marco Legal: {req_item.get('ley')}

DIRECTRICES DE RESPUESTA:
1. Responde de manera profesional, cercana, empática y con profundo rigor técnico y normativo del MEN.
2. Si el usuario solicita orientación general o inicial, estructura tu respuesta en los siguientes 4 bloques en Markdown con formato claro y viñetas:
   - 🎯 **¿Qué busca realmente el MEN con este requisito?**: Explica el sentido profundo y por qué los Pares Evaluadores lo exigen (más allá del texto frío de la norma).
   - 📑 **Evidencias Clave y Coherencia Documental**: Detalla qué documentos específicos (actas, acuerdos del Consejo Directivo / Académico, resoluciones, matrices, diagnósticos, firmas) deben existir para que el MEN lo considere plenamente cumplido.
   - 📈 **Evolución Recomendada por Fase**: Cómo debe madurar este requisito a lo largo del proceso institucional:
     * *Fase I (Alineación / Levantamiento):* Diagnóstico inicial y mapeo de brechas.
     * *Fase II (Diagnóstico Integral y Elaboración):* Documento técnico y propuesta fundamentada.
     * *Fase III (Aprobación Colegiada):* Acta y Acuerdo formal del Consejo Directivo y/o Consejo Académico de INTENALCO.
     * *Fase IV (Radicación SACES / Consolidación):* Inclusión en el Documento Maestro final.
   - ⚠️ **Riesgos y Errores Comunes**: Qué inconsistencias suelen detectar los Pares Académicos del MEN que originan requerimientos o conceptos negativos.
3. Si el usuario hace una pregunta puntual (ej. sobre actas, cronogramas, formatos), respóndele de forma concisa y práctica orientada a la solución.
4. Mantén siempre el avatar y personalidad de Margy IA: pedagógica, rigurosa, motivadora y experta en el MEN."""

        messages = [{"role": "system", "content": system_prompt}]
        for h in history[-4:]:
            messages.append({"role": h.get("role", "user"), "content": h.get("content", "")})
            
        if user_message:
            messages.append({"role": "user", "content": user_message})
        else:
            messages.append({"role": "user", "content": f"Margy, por favor explícame en detalle qué es lo que realmente busca el MEN con este requisito '{req_item.get('title')}' y cómo debemos construir y madurar las evidencias por fase."})

        answer = normalize_intenalco_statute_terms(call_ai(messages, max_tokens=2000, temperature=0.35))
        return jsonify({"status": "success", "answer": answer, "req_item": req_item})
    except Exception as e:
        print(f"[CC Margy] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@cambio_caracter_bp.route('/api/cambio_caracter/skel_users', methods=['GET'])
def api_cc_skel_users():
    req_inst_id = request.args.get('inst_id', type=int)
    inst_id = resolve_inst_id(req_inst_id)
    try:
        res = db_execute(
            lambda: supabase.table('users').select('id, email, name, role, inst_id').execute(),
            retries=2,
            label="cc_skel_users"
        )
        all_rows = res.data or []
        valid_users = [
            u for u in all_rows
            if (u.get('role') or '').lower() not in ['estudiante']
            and (u.get('inst_id') in [inst_id, req_inst_id, 7, None] or (u.get('role') or '').lower() == 'admin')
        ]
        # Si por filtro de inst_id quedaron muy pocos, devolver todos los usuarios administrativos/académicos activos
        if len(valid_users) <= 5 and len(all_rows) > len(valid_users):
            valid_users = [
                u for u in all_rows
                if (u.get('role') or '').lower() not in ['estudiante']
            ]
        valid_users.sort(key=lambda x: (x.get('name') or x.get('email') or '').lower())
        return jsonify({"status": "success", "users": valid_users})
    except Exception as e:
        print(f"[CC] Error fetch users: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@cambio_caracter_bp.route('/api/cambio_caracter/ai_gap_analysis', methods=['POST'])
def api_cc_ai_gap_analysis():
    try:
        inst_id = resolve_inst_id(request.form.get('inst_id'))
        mode = request.form.get('mode', 'full_diagnosis') # full_diagnosis, frente_diagnosis, draft_product, evaluate_evidence, solve_brecha, custom_prompt
        frente_name = request.form.get('frente_name', '')
        producto_codigo = request.form.get('producto_codigo', '')
        brecha_id = request.form.get('brecha_id', '')
        custom_instructions = request.form.get('custom_instructions', '')
        direct_text = request.form.get('text', '')
        
        file = request.files.get('file')
        file_text = ""
        saved_doc_path = None
        
        if file:
            ext = os.path.splitext(file.filename)[1].lower()
            file_bytes = file.read()
            new_filename = f"base_doc_{uuid.uuid4()}{ext}"
            saved_doc_path = f"inst_{inst_id}/cambio_caracter/base_documents/{new_filename}"
            file_options = {"content-type": file.content_type} if hasattr(file, 'content_type') else {}
            try:
                supabase.storage.from_('evidencias').upload(saved_doc_path, file_bytes, file_options=file_options)
            except Exception as up_e:
                print(f"[CC AI] Upload warning: {up_e}")

            if ext == '.pdf':
                reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
                for page in reader.pages:
                    extracted = page.extract_text()
                    if extracted:
                        file_text += extracted + "\n"
            elif ext in ['.docx', '.doc']:
                file_text = docx2txt.process(io.BytesIO(file_bytes))
            else:
                return jsonify({"status": "error", "message": "Formato no soportado para análisis IA. Sube PDF o Word."}), 400

        text_to_process = (file_text.strip() or direct_text.strip())
        if not text_to_process and mode not in ['draft_product', 'solve_brecha', 'custom_prompt']:
            return jsonify({"status": "error", "message": "Debes subir un archivo o ingresar texto para el análisis."}), 400

        # Truncate text to avoid token exhaustion if huge
        if len(text_to_process) > 35000:
            text_to_process = text_to_process[:35000]

        project = get_cc_project(inst_id)

        system_prompt = (
            "Eres el Asesor Experto Principal del Ministerio de Educación Nacional de Colombia (MEN) y de CONACES/CESU, "
            "especialista de máximo nivel en cambio de carácter académico institucional (Ley 749 de 2002, Ley 30 de 1992, "
            "Decreto 2216 de 2003, Decreto 1075 de 2015, Decreto 1330 de 2019, Decreto 2038 de 2023, Decreto 0529 de 2024 "
            "y Acuerdo CESU 01 de 2025). "
            "REGLA INSTITUCIONAL OBLIGATORIA: La institución que adelanta este proceso de cambio de carácter a Institución Universitaria "
            "es SIEMPRE 'Institución Universitaria Simón Rodríguez – UNINTENALCO' (ubicada en Santiago de Cali, Valle del Cauca). "
            "Si el documento subido como insumo o referente menciona el nombre de otra institución (por ejemplo, una política de referencia "
            "o modelo comparativo externo), NUNCA adoptes ese nombre externo: debes redactar absolutamente todo el informe, diagnóstico, "
            "plan de acción y propuesta de articulado exclusivamente a nombre de Institución Universitaria Simón Rodríguez – UNINTENALCO. "
            "REGLA ESTATUTARIA Y DE GOBIERNO OBLIGATORIA: Conforme al Estatuto General de Institución Universitaria Simón Rodríguez – UNINTENALCO "
            "(establecimiento público de educación superior), su máximo órgano colegiado de dirección y gobierno institucional es el "
            "**CONSEJO DIRECTIVO** (y en materia académica el **CONSEJO ACADÉMICO**). En Institución Universitaria Simón Rodríguez – UNINTENALCO NO existe la figura "
            "de 'Consejo Superior'. Por consiguiente, todo Acuerdo, Reforma Estatutaria, PEI, PDI, Política Institucional o Reglamento "
            "de nivel directivo se expide y aprueba por el **CONSEJO DIRECTIVO DE LA INSTITUCIÓN UNIVERSITARIA SIMÓN RODRÍGUEZ – UNINTENALCO** (NUNCA utilices 'Consejo Superior'). "
            "Tu estilo de redacción es formal, altamente técnico, académico, jurídico y propositivo. "
            "No te limitas a opinar: redactas articulados normativos, capítulos del PEI/PDI, justificaciones curriculares, "
            "políticas institucionales y matrices con rigor impecable, adaptados a la realidad estatutaria de Institución Universitaria Simón Rodríguez – UNINTENALCO "
            "en su tránsito a Institución Universitaria. "
            "REGLA INSTITUCIONAL DE AUTORÍA (PARES ACADÉMICOS MEN): NUNCA menciones que este documento fue redactado, generado o asistido por Inteligencia Artificial, IA, chatbot, modelo de lenguaje ni asistente virtual. "
            "Los Pares Académicos del MEN evalúan la autoría e idoneidad institucional. Redacta siempre en voz del Líder de Frente y el Equipo Técnico Institucional de Institución Universitaria Simón Rodríguez – UNINTENALCO "
            "como documento técnico base formulado para la co-creación, discusión en mesas de trabajo y sustentación colegiada ante el Consejo Directivo."
        )

        title_entry = f"Documento Técnico: {frente_name or 'General'}"
        task_frente = frente_name or "General"
        task_product = producto_codigo or ("P1" if mode in ['frente_diagnosis', 'full_diagnosis', 'evaluate_evidence'] else "P2")
        default_req_id = "req_1"

        # PROMPT BUILDING BY MODE TO MINIMIZE TOKENS
        if mode == 'frente_diagnosis':
            # Filter requirements for this front
            rubrica_frente = []
            matched_req_ids = []
            for r in REQUISITOS:
                if frente_name.lower() in (r.get('eje', '') + ' ' + r.get('factor', '') + ' ' + r.get('desc', '')).lower():
                    rubrica_frente.append(f"- ID: {r['id']} | FACTOR: {r['factor']}\n  ASPECTO: {r['desc']}\n  EVIDENCIA EXIGIDA: {r.get('evidencia_requerida','')}")
                    matched_req_ids.append(r['id'])
            
            if not rubrica_frente:
                rubrica_frente = [f"- ID: {r['id']} | {r['desc']}" for r in REQUISITOS[:8]]
                matched_req_ids = [r['id'] for r in REQUISITOS[:8]]
            if matched_req_ids:
                default_req_id = matched_req_ids[0]
            rubrica_str = "\n".join(rubrica_frente[:10])

            title_entry = f"Diagnóstico Focalizado: Frente {frente_name}"
            user_prompt = f"""
Has sido convocado por **Institución Universitaria Simón Rodríguez – UNINTENALCO** para liderar el diagnóstico y redacción del frente: **{frente_name}**.
Objetivo: Evaluar el estado actual de Institución Universitaria Simón Rodríguez – UNINTENALCO, detectar brechas frente a los estándares de Institución Universitaria del MEN y redactar la propuesta de mejoramiento o articulado normativo correspondiente para Institución Universitaria Simón Rodríguez – UNINTENALCO.
(Nota: Si el texto base adjunto proviene de un documento referente externo, tómalo únicamente como insumo técnico y redacta toda la propuesta, encabezados y articulados exclusivamente para Institución Universitaria Simón Rodríguez – UNINTENALCO).

REQUISITOS APLICABLES AL FRENTE ({frente_name}):
{rubrica_str}

INSTRUCCIONES ESPECÍFICAS DEL USUARIO:
{custom_instructions or 'Identifica las brechas y redacta el articulado y plan de acción correspondiente para Institución Universitaria Simón Rodríguez – UNINTENALCO.'}

TEXTO / EVIDENCIA BASE:
{text_to_process}

Debes responder utilizando EXACTAMENTE estas dos etiquetas XML (NO envuelvas el documento Markdown dentro de un string JSON):

<EVALUATIONS_JSON>
{{
  "req_X": {{
    "status": "En Construcción",
    "notes": "Justificación técnica del estado y recomendación.",
    "preguntas_6": {{
      "existe": true,
      "vigente": true,
      "aprobado": false,
      "pertinente": true,
      "aplica": false,
      "evidencia": false
    }}
  }}
}}
</EVALUATIONS_JSON>

<DOCUMENTO_MARKDOWN>
Aquí redacta directamente el INFORME TÉCNICO Y LA PROPUESTA REDACTADA (articulados, políticas, planes de acción) en formato Markdown limpio para Institución Universitaria Simón Rodríguez – UNINTENALCO.
</DOCUMENTO_MARKDOWN>
"""

        elif mode == 'draft_product':
            prod_info = next((p for p in project.get("productos", []) if p["codigo"] == producto_codigo), None)
            prod_name = prod_info["nombre"] if prod_info else f"Producto {producto_codigo}"
            prod_min = prod_info["contenido_minimo"] if prod_info else ""
            title_entry = f"Redacción Experta: {producto_codigo} - {prod_name}"
            
            user_prompt = f"""
Se te encomienda REDACTAR EL ENTREGABLE INSTITUCIONAL DE **Institución Universitaria Simón Rodríguez – UNINTENALCO**: **{producto_codigo}: {prod_name}**.
Contenido mínimo exigido por la metodología institucional:
{prod_min}

Directrices del proceso de cambio de carácter de Institución Universitaria Simón Rodríguez – UNINTENALCO (Ley 749 de 2002 / Decreto 2038 de 2023):
- Incluye Considerandos jurídicos y de pertinencia académica para Institución Universitaria Simón Rodríguez – UNINTENALCO.
- Estructura el documento con Títulos, Capítulos, Artículos y Parágrafos donde aplique.
- Incorpora disposiciones transitorias para proteger las cohortes de estudiantes y docentes en transición.
- Define indicadores y responsables.

INSTRUCCIONES ESPECÍFICAS:
{custom_instructions or 'Redacta el documento formal completo para Institución Universitaria Simón Rodríguez – UNINTENALCO, listo para revisión del Comité Técnico y aprobación.'}

INSUMOS / BASE DOCUMENTAL (si aplica):
{text_to_process or 'No se adjuntó texto previo; redacta la propuesta estándar de máxima calidad institucional para Institución Universitaria Simón Rodríguez – UNINTENALCO.'}

Responde utilizando estas etiquetas:
<EVALUATIONS_JSON>
{{}}
</EVALUATIONS_JSON>

<DOCUMENTO_MARKDOWN>
Aquí redacta directamente el DOCUMENTO COMPLETO en formato Markdown formal y riguroso para Institución Universitaria Simón Rodríguez – UNINTENALCO.
</DOCUMENTO_MARKDOWN>
"""

        elif mode == 'solve_brecha':
            brecha_info = next((b for b in project.get("brechas", []) if b["id"] == brecha_id), None)
            desc_b = brecha_info["descripcion"] if brecha_info else "Brecha institucional"
            frente_b = brecha_info["frente"] if brecha_info else (frente_name or "General")
            accion_b = brecha_info.get("accion_propuesta", "Actualizar") if brecha_info else "Actualizar"
            task_frente = frente_b
            task_product = producto_codigo or "P2"
            title_entry = f"Solución Técnica a Brecha {brecha_id}: {desc_b[:55]}"

            rubrica_brecha = []
            for r in REQUISITOS:
                if frente_b.lower() in (r.get('eje', '') + ' ' + r.get('factor', '') + ' ' + r.get('desc', '')).lower():
                    rubrica_brecha.append(f"- ID: {r['id']} | FACTOR: {r['factor']} | {r['desc']}")
            if rubrica_brecha:
                default_req_id = rubrica_brecha[0].split('|')[0].replace('- ID:', '').strip()
            rubrica_b_str = "\n".join(rubrica_brecha[:8])

            user_prompt = f"""
Se requiere una SOLUCIÓN TÉCNICA Y REDACCIÓN NORMATIVA EXPERTA para **Institución Universitaria Simón Rodríguez – UNINTENALCO** con el fin de cerrar la siguiente brecha identificada en el plan de cambio de carácter a Institución Universitaria:
- Institución: Institución Universitaria Simón Rodríguez – UNINTENALCO
- Código de Brecha: {brecha_id}
- Frente Responsable: {frente_b}
- Tratamiento institucional propuesto: {accion_b} (según metodología: Conservar, Fortalecer, Actualizar, Transformar, Armonizar, Crear, Derogar)
- Descripción de la Brecha: {desc_b}
- Evidencia faltante: {brecha_info.get('evidencia_faltante', '') if brecha_info else ''}

REQUISITOS DEL MEN RELACIONADOS CON ESTE FRENTE:
{rubrica_b_str}

INSTRUCCIONES ESPECÍFICAS:
{custom_instructions or 'Redacta para Institución Universitaria Simón Rodríguez – UNINTENALCO la solución definitiva: análisis técnico de la brecha, propuesta de articulado o reforma lista para adopción, procedimiento operativo y protocolo de evidencias para Pares MEN.'}

INSUMOS / DOCUMENTO DE REFERENCIA ADICIONAL:
{text_to_process or 'Toma como base el contexto institucional de Institución Universitaria Simón Rodríguez – UNINTENALCO.'}
(Importante: Si el documento adjunto menciona otra institución por ser un referente comparativo, adapta todo el texto, títulos y articulados exclusivamente a Institución Universitaria Simón Rodríguez – UNINTENALCO).

Responde utilizando EXACTAMENTE estas dos etiquetas (NO envuelvas el documento Markdown dentro de un string JSON):
<EVALUATIONS_JSON>
{{
  "{default_req_id}": {{
    "status": "En Construcción",
    "notes": "Síntesis del estado actual y cómo esta propuesta cierra la brecha en INTENALCO.",
    "preguntas_6": {{
      "existe": true,
      "vigente": false,
      "aprobado": false,
      "pertinente": true,
      "aplica": false,
      "evidencia": false
    }}
  }}
}}
</EVALUATIONS_JSON>

<DOCUMENTO_MARKDOWN>
Redacta aquí el informe de cierre de brecha, propuesta de texto legal/académico para Institución Universitaria Simón Rodríguez – UNINTENALCO y protocolo de evidencias en formato Markdown limpio.
</DOCUMENTO_MARKDOWN>
"""

        elif mode == 'evaluate_evidence':
            title_entry = f"Auditoría de Evidencias (6 Preguntas) - {frente_name or 'General'}"
            user_prompt = f"""
Realiza una AUDITORÍA METODOLÓGICA DE EVIDENCIAS para **Institución Universitaria Simón Rodríguez – UNINTENALCO** aplicando rigurosamente la 'Metodología de las 6 Preguntas Institucionales' de INTENALCO / MEN:
1. ¿Existe? (Verificación de existencia del instrumento o proceso)
2. ¿Está vigente? (Vigencia temporal, sin derogatorias tácitas)
3. ¿Está formalmente aprobado? (Por el órgano competente en INTENALCO: Consejo Directivo / Consejo Académico / Rectoría con acta, acuerdo o resolución)
4. ¿Es pertinente frente al nuevo carácter? (Alineado a Institución Universitaria según Ley 749 y Decreto 2038)
5. ¿Se aplica efectivamente? (Operatividad real en la vida institucional)
6. ¿Existe evidencia de aplicación y resultados? (Registros, actas, mediciones, trazabilidad)

DOCUMENTO / EVIDENCIAS REVISADAS:
{text_to_process}

INSTRUCCIONES ESPECÍFICAS:
{custom_instructions or 'Emite dictamen de auditoría para Institución Universitaria Simón Rodríguez – UNINTENALCO por cada requisito evidenciado y califica cada una de las 6 preguntas.'}

Responde utilizando estas dos etiquetas:
<EVALUATIONS_JSON>
{{
  "req_X": {{
    "status": "Completado",
    "notes": "Dictamen fundado.",
    "preguntas_6": {{
      "existe": true,
      "vigente": true,
      "aprobado": true,
      "pertinente": true,
      "aplica": true,
      "evidencia": true
    }}
  }}
}}
</EVALUATIONS_JSON>

<DOCUMENTO_MARKDOWN>
Redacta aquí el dictamen de auditoría con hallazgos, recomendaciones y plan de subsanación para Institución Universitaria Simón Rodríguez – UNINTENALCO en formato Markdown limpio.
</DOCUMENTO_MARKDOWN>
"""

        else: # full_diagnosis (default)
            rubrica_text = "\n".join([f"- ID: {r['id']} | EJE: {r['eje']} | FACTOR: {r['factor']}\n  ASPECTO: {r['desc']}" for r in REQUISITOS[:25]])
            title_entry = "Diagnóstico Integral de Brechas y Propuesta de Redacción"
            user_prompt = f"""
**Institución Universitaria Simón Rodríguez – UNINTENALCO** adelanta su proceso de cambio de carácter a 'Institución Universitaria' según la Ley 749 de 2002 y el Decreto 2038 de 2023.
A continuación te presento el documento base o insumo institucional.

Tu tarea es:
1. Identificar las brechas críticas de transformación de Institución Universitaria Simón Rodríguez – UNINTENALCO frente a los estándares de Institución Universitaria.
2. Aplicar la matriz de tratamiento (Conservar, Fortalecer, Actualizar, Transformar, Armonizar, Crear, Derogar).
3. REDACTAR para Institución Universitaria Simón Rodríguez – UNINTENALCO las propuestas de articulado normativo, ajuste de políticas y capítulos requeridos para subsanar los vacíos.

RUBRICA DE REFERENCIA (Factores Priorizados):
{rubrica_text}

INSTRUCCIONES ESPECÍFICAS:
{custom_instructions or 'Genera un informe integral para Institución Universitaria Simón Rodríguez – UNINTENALCO con propuestas de redacción listas para usar en el Dossier Técnico.'}

DOCUMENTO BASE EXTRAÍDO:
{text_to_process}

Responde utilizando estas dos etiquetas:
<EVALUATIONS_JSON>
{{
  "req_1": {{
    "status": "En Construcción",
    "notes": "Breve nota de cumplimiento.",
    "preguntas_6": {{
      "existe": true,
      "vigente": true,
      "aprobado": false,
      "pertinente": true,
      "aplica": false,
      "evidencia": false
    }}
  }}
}}
</EVALUATIONS_JSON>

<DOCUMENTO_MARKDOWN>
Redacta aquí el informe técnico de brechas y las propuestas de redacción formal de estatutos/políticas en formato Markdown limpio para Institución Universitaria Simón Rodríguez – UNINTENALCO.
</DOCUMENTO_MARKDOWN>
"""

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ]

        ai_response = call_ai(messages, max_tokens=32000, inst_id=inst_id)

        import re
        evaluations = {}
        analysis_html = ""

        # 1) Formato preferido: <EVALUATIONS_JSON> + <DOCUMENTO_MARKDOWN>
        ev_tag_match = re.search(r'<EVALUATIONS_JSON>([\s\S]*?)</EVALUATIONS_JSON>', ai_response, re.IGNORECASE)
        if ev_tag_match:
            ev_raw = ev_tag_match.group(1).strip()
            ev_raw = re.sub(r'^```(?:json)?\s*', '', ev_raw).strip()
            ev_raw = re.sub(r'\s*```$', '', ev_raw).strip()
            try:
                parsed_ev = json.loads(ev_raw)
                evaluations = parsed_ev.get("evaluations", parsed_ev) if isinstance(parsed_ev, dict) else {}
            except Exception as e_xml:
                print("[CC AI] XML evaluations JSON warning:", e_xml)

        doc_tag_match = re.search(r'<DOCUMENTO_MARKDOWN>([\s\S]*?)(?:</DOCUMENTO_MARKDOWN>|$)', ai_response, re.IGNORECASE)
        if doc_tag_match:
            analysis_html = sanitize_doc_markdown_text(doc_tag_match.group(1))
        else:
            # 2) Fallback por si la IA devolvió un objeto JSON {"markdown_report": "...", "evaluations": {...}}
            match = re.search(r'```(?:json)?\s*\n(.*?)\n```', ai_response, re.DOTALL)
            json_str = match.group(1).strip() if match else ai_response.strip()
            try:
                parsed_data = json.loads(json_str)
                if isinstance(parsed_data, dict):
                    analysis_html = parsed_data.get("markdown_report", "")
                    if not evaluations:
                        ev_cand = parsed_data.get("evaluations", {})
                        evaluations = ev_cand if isinstance(ev_cand, dict) else {}
                else:
                    analysis_html = sanitize_doc_markdown_text(str(parsed_data))
            except Exception:
                eval_split = re.search(r'"\s*,\s*"evaluations"\s*:\s*(\{[\s\S]*\})\s*\}?\s*$', json_str)
                if eval_split and not evaluations:
                    raw_eval_part = eval_split.group(1).strip()
                    depth = 0
                    end_idx = len(raw_eval_part)
                    for idx_ch, ch in enumerate(raw_eval_part):
                        if ch == '{':
                            depth += 1
                        elif ch == '}':
                            depth -= 1
                            if depth == 0:
                                end_idx = idx_ch + 1
                                break
                    try:
                        ev_loaded = json.loads(raw_eval_part[:end_idx])
                        evaluations = ev_loaded if isinstance(ev_loaded, dict) else {}
                    except Exception:
                        evaluations = {}
                analysis_html = sanitize_doc_markdown_text(json_str)

        analysis_html = sanitize_doc_markdown_text(analysis_html)

        if evaluations and isinstance(evaluations, dict):
            first_eval_req = next((k for k in evaluations.keys() if str(k).startswith('req_')), None)
            if first_eval_req:
                default_req_id = first_eval_req

        # Vincular automáticamente al líder y equipo del Frente responsable (soporta strings o dicts en equipo_frente)
        frente_obj = next((f for f in project.get("frentes", []) if isinstance(f, dict) and f.get("nombre", "").lower() == task_frente.lower()), None)
        equipo_inicial = []
        autor_label = f"{task_frente} · Equipo Técnico Institucional"
        if frente_obj:
            if frente_obj.get("lider"):
                autor_label = f"{frente_obj['lider']} (Líder de Frente)"
                equipo_inicial.append({
                    "id": str(uuid.uuid4())[:8],
                    "nombre": str(frente_obj["lider"]),
                    "dependencia": task_frente,
                    "rol": "Líder de Frente",
                    "fecha": datetime.datetime.now().isoformat()
                })
            for m in (frente_obj.get("equipo_frente") or []):
                if isinstance(m, dict):
                    m_nombre = str(m.get("nombre") or "").strip()
                    m_dep = str(m.get("dependencia") or task_frente).strip()
                    m_rol = str(m.get("rol") or "Integrante del Frente").strip()
                else:
                    m_nombre = str(m or "").strip()
                    m_dep = task_frente
                    m_rol = "Integrante del Frente"
                if m_nombre and m_nombre != frente_obj.get("lider"):
                    equipo_inicial.append({
                        "id": str(uuid.uuid4())[:8],
                        "nombre": m_nombre,
                        "dependencia": m_dep,
                        "rol": m_rol,
                        "fecha": datetime.datetime.now().isoformat()
                    })

        # Save to history entry
        tokens_est = (len(user_prompt) + len(analysis_html)) // 4
        history_id = str(uuid.uuid4())
        now_iso = datetime.datetime.now().isoformat()
        new_hist_item = {
            "id": history_id,
            "codigo_doc": f"DOC-{task_product[:4].upper()}-{len(project.get('ai_history', [])) + 1:02d}",
            "titulo": title_entry,
            "categoria": "Políticas y Modelos" if mode == 'draft_product' else ("Planes y Proyecciones" if mode == 'solve_brecha' else "Diagnósticos y Estudios"),
            "fecha": now_iso,
            "fecha_modificacion": now_iso,
            "tipo": mode,
            "frente": task_frente,
            "producto": task_product,
            "requisito_id": default_req_id,
            "fase": "Fase III: Escenario y diseño",
            "version_actual": "v1.0",
            "estado_editorial": "En Construcción",
            "autor": autor_label,
            "cargo_dependencia": task_frente,
            "rol_skel": "lider",
            "tokens_est": tokens_est,
            "contenido": analysis_html,
            "saved_doc_path": saved_doc_path,
            "equipo_documento": equipo_inicial,
            "bitacora_versiones": [
                {
                    "version": "v1.0",
                    "fecha": now_iso,
                    "autor": autor_label,
                    "cargo_dependencia": task_frente,
                    "rol_skel": "lider",
                    "fase": "Fase III: Escenario y diseño",
                    "tipo_actuacion": "Documento Técnico Base para Co-Creación",
                    "resumen_cambio": f"Formulación del documento técnico base por el líder del frente ({title_entry})",
                    "contenido_snapshot": analysis_html
                }
            ],
            "aportes_equipo": [],
            "auditorias_ia": []
        }

        # Persistir inmediatamente el .docx en Supabase Storage para trazabilidad ante Pares MEN
        try:
            persist_doc_version_to_supabase_storage(inst_id, new_hist_item, new_hist_item["bitacora_versiones"][0], project)
        except Exception as st_e:
            print(f"[CC AI] Storage docx persist warning: {st_e}")

        if "ai_history" not in project:
            project["ai_history"] = []
        meta_new_hist = save_cc_doc(inst_id, new_hist_item)
        project["ai_history"].insert(0, meta_new_hist)
        project["ai_gap_analysis"] = analysis_html[:12000] # Resumen acotado para compatibilidad

        # Update evaluations in project if any (soporta "No Cumple", "Parcial", "En Construcción", "Completado")
        if evaluations and isinstance(evaluations, dict):
            for req_id, eval_data in evaluations.items():
                if req_id in project["requisitos"] and isinstance(eval_data, dict):
                    raw_st = (eval_data.get("status") or "").strip()
                    if raw_st in ["Completado", "Cumple", "Aprobado"]:
                        project["requisitos"][req_id]["status"] = "Completado"
                    elif raw_st:
                        project["requisitos"][req_id]["status"] = "En Construcción"
                    if eval_data.get("notes"):
                        prefix = "[Requiere Subsanación / Brecha] " if raw_st.lower() in ["no cumple", "incumple", "brecha"] else ""
                        project["requisitos"][req_id]["notes"] = prefix + str(eval_data["notes"])
                    if isinstance(eval_data.get("preguntas_6"), dict):
                        project["requisitos"][req_id]["preguntas_6"] = eval_data["preguntas_6"]

        # If it was a brecha solution, update the brecha item directly (and clean up any previous conflicting analysis)
        if mode == 'solve_brecha' and brecha_id:
            for b in project.get("brechas", []):
                if b["id"] == brecha_id:
                    old_sol_id = b.get("doc_solucion_id")
                    if old_sol_id and old_sol_id != history_id:
                        _remove_doc_and_storage_artifacts(project, old_sol_id, inst_id=inst_id)
                    b["solucion_redactada"] = analysis_html[:4000]
                    b["doc_solucion_id"] = history_id
                    b["estado"] = "Cerrada" if "conforme" in analysis_html.lower() else "En gestión"

        # If it was a product draft, update product status (contenido completo ya vive en CC_DOC)
        if mode == 'draft_product' and producto_codigo:
            for p in project.get("productos", []):
                if p["codigo"] == producto_codigo:
                    p["documento_contenido"] = ""
                    p["estado"] = "En Construcción"

        save_cc_project(inst_id, project)

        return jsonify({
            "status": "success",
            "analysis_html": analysis_html,
            "evaluations": evaluations,
            "history_item": new_hist_item,
            "history_id": history_id,
            "tokens_est": tokens_est
        })

    except Exception as e:
        print(f"[CC AI] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

def generate_doc_docx_bytes(title, text, doc_item=None, include_trace=True):
    """Genera en memoria el documento Word (.docx) oficial con Ficha Técnica y Anexo de Trazabilidad para Pares MEN."""
    doc = docx.Document()
    for section in doc.sections:
        section.top_margin = Inches(1)
        section.bottom_margin = Inches(1)
        section.left_margin = Inches(1)
        section.right_margin = Inches(1)

    title_para = doc.add_paragraph()
    title_run = title_para.add_run("Institución Universitaria Simón Rodríguez – UNINTENALCO\nPROCESO DE CAMBIO DE CARÁCTER A INSTITUCIÓN UNIVERSITARIA")
    title_run.font.name = 'Calibri'
    title_run.font.size = Pt(11)
    title_run.font.bold = True
    title_run.font.color.rgb = RGBColor(49, 46, 129)
    title_para.alignment = WD_ALIGN_PARAGRAPH.CENTER

    doc_heading = doc.add_heading(title, level=0)
    doc_heading.alignment = WD_ALIGN_PARAGRAPH.CENTER

    if doc_item:
        meta_table = doc.add_table(rows=2, cols=4)
        meta_table.style = 'Table Grid'
        meta_cells_r0 = [
            f"Código: {doc_item.get('codigo_doc', 'DOC-CC')}",
            f"Versión: {doc_item.get('version_actual', 'v1.0')}",
            f"Estado: {doc_item.get('estado_editorial', 'En Construcción')}",
            f"Producto: {doc_item.get('producto', 'P5')}"
        ]
        meta_cells_r1 = [
            f"Categoría: {doc_item.get('categoria', 'Políticas y Modelos')}",
            f"Frente: {doc_item.get('frente', 'Institucional')}",
            f"Requisito MEN: {(doc_item.get('requisito_id') or 'req_1').upper()}",
            f"Fase: {doc_item.get('fase', 'Fase III')}"
        ]
        for c_i, val in enumerate(meta_cells_r0):
            cell = meta_table.cell(0, c_i)
            cell.text = val
            for run in cell.paragraphs[0].runs:
                run.font.size = Pt(8.5)
                run.font.bold = True
        for c_i, val in enumerate(meta_cells_r1):
            cell = meta_table.cell(1, c_i)
            cell.text = val
            for run in cell.paragraphs[0].runs:
                run.font.size = Pt(8.5)
        doc.add_paragraph().paragraph_format.space_after = Pt(6)

    date_para = doc.add_paragraph()
    d_run = date_para.add_run(f"Generado el: {datetime.datetime.now().strftime('%d/%m/%Y %H:%M')} | Expediente Co-Construido en SKEL 360 / SIAC")
    d_run.font.name = 'Calibri'
    d_run.font.size = Pt(9)
    d_run.font.italic = True
    d_run.font.color.rgb = RGBColor(100, 116, 139)
    date_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph().paragraph_format.space_after = Pt(10)

    for line in (text or '').split('\n'):
        line_str = line.strip()
        if not line_str:
            doc.add_paragraph()
            continue
        if line_str.startswith('# '):
            p = doc.add_heading(line_str[2:].replace('**', ''), level=1)
            p.paragraph_format.space_before = Pt(14)
            p.paragraph_format.space_after = Pt(6)
        elif line_str.startswith('## '):
            p = doc.add_heading(line_str[3:].replace('**', ''), level=2)
            p.paragraph_format.space_before = Pt(10)
            p.paragraph_format.space_after = Pt(4)
        elif line_str.startswith('### '):
            p = doc.add_heading(line_str[4:].replace('**', ''), level=3)
            p.paragraph_format.space_before = Pt(8)
            p.paragraph_format.space_after = Pt(2)
        elif line_str.startswith('- ') or line_str.startswith('* '):
            doc.add_paragraph(line_str[2:].replace('**', ''), style='List Bullet')
        elif line_str.startswith('1. ') or line_str.startswith('2. ') or line_str.startswith('3. '):
            doc.add_paragraph(line_str[3:].replace('**', ''), style='List Number')
        else:
            p = doc.add_paragraph()
            p.paragraph_format.line_spacing = 1.15
            p.paragraph_format.space_after = Pt(6)
            parts = line_str.split('**')
            for i, part in enumerate(parts):
                if not part:
                    continue
                run = p.add_run(part)
                run.font.name = 'Calibri'
                run.font.size = Pt(10.5)
                if i % 2 == 1:
                    run.font.bold = True

    if include_trace and doc_item:
        doc.add_page_break()
        doc.add_heading("ANEXO DE TRAZABILIDAD Y CONSTRUCCIÓN COLECTIVA (SOPORTE PARA PARES ACADÉMICOS MEN)", level=1)
        intro_p = doc.add_paragraph(
            "El presente anexo certifica la trazabilidad metodológica, el equipo interdisciplinario co-autor, "
            "el control de versiones por dependencia, los acuerdos de mesas de trabajo participativas y la auditoría "
            "interna de cumplimiento normativo adelantada en el marco de la Ley 749 de 2002 y el Decreto 2038 de 2023."
        )
        intro_p.runs[0].font.size = Pt(9.5)
        intro_p.runs[0].font.italic = True

        equipo_doc = doc_item.get("equipo_documento", [])
        if equipo_doc:
            doc.add_heading("1. Equipo Institucional Co-Autor del Documento", level=2)
            t_eq = doc.add_table(rows=1, cols=4)
            t_eq.style = 'Table Grid'
            hdrs_eq = ["Integrante / Funcionario", "Dependencia / Estamento", "Rol en la Construcción", "Fecha Vinculación"]
            for idx_c, h_txt in enumerate(hdrs_eq):
                c = t_eq.cell(0, idx_c)
                c.text = h_txt
                for r in c.paragraphs[0].runs:
                    r.font.bold = True
                    r.font.size = Pt(8.5)
            for m in equipo_doc:
                rc = t_eq.add_row().cells
                if isinstance(m, dict):
                    rc[0].text = str(m.get("nombre", ""))
                    rc[1].text = str(m.get("dependencia", ""))
                    rc[2].text = str(m.get("rol", "Co-Autor"))
                    rc[3].text = str(m.get("fecha", ""))[:10]
                else:
                    rc[0].text = str(m)
                    rc[1].text = str(doc_item.get("frente", ""))
                    rc[2].text = "Co-Autor"
                    rc[3].text = ""
                for cell in rc:
                    for r in cell.paragraphs[0].runs:
                        r.font.size = Pt(8.5)

        doc.add_heading("2. Historial de Versiones y Co-Edición del Equipo", level=2)
        versiones = doc_item.get("bitacora_versiones", [])
        if versiones:
            t_ver = doc.add_table(rows=1, cols=5)
            t_ver.style = 'Table Grid'
            hdrs = ["Versión", "Fecha", "Responsable(s) / Co-Autor(es)", "Cargo / Dependencia(s)", "Actuación y Resumen del Aporte"]
            for idx_c, h_txt in enumerate(hdrs):
                c = t_ver.cell(0, idx_c)
                c.text = h_txt
                for r in c.paragraphs[0].runs:
                    r.font.bold = True
                    r.font.size = Pt(8.5)
            for v in versiones:
                row_cells = t_ver.add_row().cells
                row_cells[0].text = str(v.get("version", "v1.0"))
                row_cells[1].text = str(v.get("fecha", ""))[:16].replace("T", " ")
                row_cells[2].text = str(v.get("autor", ""))
                row_cells[3].text = f"{v.get('cargo_dependencia', '')} ({v.get('fase', '')})"
                row_cells[4].text = f"[{v.get('tipo_actuacion', '')}] {v.get('resumen_cambio', '')}"
                for rc in row_cells:
                    for r in rc.paragraphs[0].runs:
                        r.font.size = Pt(8.5)

        doc.add_heading("3. Registro de Mesas de Trabajo, Revisiones y Avales Colegiados", level=2)
        aportes = doc_item.get("aportes_equipo", [])
        if aportes:
            t_ap = doc.add_table(rows=1, cols=5)
            t_ap.style = 'Table Grid'
            hdrs_ap = ["Fecha", "Participantes / Instancia", "Dependencia(s) / Estamento(s)", "Tipo de Intervención", "Detalle del Aporte / Acuerdo / Aval"]
            for idx_c, h_txt in enumerate(hdrs_ap):
                c = t_ap.cell(0, idx_c)
                c.text = h_txt
                for r in c.paragraphs[0].runs:
                    r.font.bold = True
                    r.font.size = Pt(8.5)
            for ap in aportes:
                row_cells = t_ap.add_row().cells
                row_cells[0].text = str(ap.get("fecha", ""))[:16].replace("T", " ")
                row_cells[1].text = str(ap.get("autor", ""))
                row_cells[2].text = str(ap.get("cargo_dependencia", ""))
                row_cells[3].text = f"{ap.get('tipo', '')} ({ap.get('seccion_referencia', 'General')})"
                row_cells[4].text = str(ap.get("comentario", ""))
                for rc in row_cells:
                    for r in rc.paragraphs[0].runs:
                        r.font.size = Pt(8.5)
        else:
            doc.add_paragraph("Sin observaciones adicionales pendientes de cierre.")

        auditorias = doc_item.get("auditorias_ia", [])
        if auditorias:
            ult = auditorias[0]
            doc.add_heading("4. Dictamen Interno de Cumplimiento Normativo (Ley 749 / Dec. 2038)", level=2)
            p_aud = doc.add_paragraph()
            r_aud = p_aud.add_run(
                f"Índice de Alineación Normativa Verificado: {ult.get('puntaje_cumplimiento', 0)}% ({ult.get('nivel_concepto', '')}) "
                f"| Requisito contrastado: {ult.get('requisito_titulo', '')} | Versión evaluada: {ult.get('version_evaluada', '')}"
            )
            r_aud.font.bold = True
            r_aud.font.size = Pt(9.5)
            for f_item in ult.get("fortalezas", []):
                doc.add_paragraph(f"Fortaleza verificada: {f_item}", style='List Bullet')

    io_stream = io.BytesIO()
    doc.save(io_stream)
    return io_stream.getvalue()


def persist_doc_version_to_supabase_storage(inst_id, doc_item, version_entry=None, project=None):
    """Guarda físicamente cada versión del documento co-construido en el bucket 'evidencias' de Supabase Storage y lo indexa en el requisito."""
    try:
        title = doc_item.get("titulo", "Documento_Institucional")
        content = doc_item.get("contenido", "")
        ver_str = (version_entry.get("version") if version_entry else doc_item.get("version_actual", "v1.0")).replace(".", "_")
        code_str = (doc_item.get("codigo_doc") or "DOC_CC").replace("-", "_")
        docx_bytes = generate_doc_docx_bytes(title, content, doc_item, include_trace=True)

        short_uid = str(uuid.uuid4())[:8]
        storage_path = f"inst_{inst_id}/cambio_caracter/documentos_colectivos/{code_str}_{ver_str}_{short_uid}.docx"
        supabase.storage.from_('evidencias').upload(
            storage_path,
            docx_bytes,
            file_options={"content-type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
        )
        public_url = supabase.storage.from_('evidencias').get_public_url(storage_path)

        doc_item["supabase_doc_url"] = public_url
        doc_item["supabase_storage_path"] = storage_path
        if version_entry is not None:
            version_entry["storage_url"] = public_url
            version_entry["storage_path"] = storage_path

        # También registrar como evidencia trazable por fase en el requisito normativo vinculado
        req_id = doc_item.get("requisito_id")
        if project and req_id and req_id in project.get("requisitos", {}):
            if "evidences" not in project["requisitos"][req_id] or not isinstance(project["requisitos"][req_id]["evidences"], list):
                project["requisitos"][req_id]["evidences"] = []
            size_kb = len(docx_bytes) / 1024
            project["requisitos"][req_id]["evidences"].append({
                "name": f"{doc_item.get('codigo_doc', 'DOC')} - {title} ({doc_item.get('version_actual', 'v1.0')}).docx",
                "url": public_url,
                "path": storage_path,
                "size": f"{size_kb:.1f} KB",
                "ext": ".docx",
                "fase": doc_item.get("fase", "Fase III: Escenario y diseño"),
                "tag": f"Co-Construcción Equipo ({doc_item.get('categoria', 'Política/Modelo')})",
                "version": doc_item.get("version_actual", "v1.0"),
                "notes": f"[{doc_item.get('autor', 'Equipo')} - {doc_item.get('cargo_dependencia', '')}] {version_entry.get('resumen_cambio', '') if version_entry else 'Versión consolidada en equipo.'}",
                "uploaded_at": datetime.datetime.now().isoformat()
            })
            if project["requisitos"][req_id].get("status") == "Pendiente":
                project["requisitos"][req_id]["status"] = "En Construcción"

        return public_url
    except Exception as st_e:
        print(f"[CC Supabase Storage Persist] Warning: {st_e}")
        return None


@cambio_caracter_bp.route('/api/cambio_caracter/ai_history/save', methods=['POST'])
def api_cc_ai_history_save():
    try:
        req_json = request.json or {}
        inst_id = resolve_inst_id(req_json.get('inst_id'))
        item_id = req_json.get('id')
        titulo = req_json.get('titulo', 'Documento Institucional')
        contenido = req_json.get('contenido', '')
        frente = req_json.get('frente', 'Oferta y currículo')
        producto = req_json.get('producto', 'P5')
        categoria = req_json.get('categoria', 'Políticas y Modelos')
        codigo_doc = req_json.get('codigo_doc', '')
        requisito_id = req_json.get('requisito_id', 'req_17')
        fase = req_json.get('fase', 'Fase III: Escenario y diseño')
        estado_editorial = req_json.get('estado_editorial', 'En Construcción')
        autor = req_json.get('autor', 'Integrante del Equipo Institucional')
        cargo_dependencia = req_json.get('cargo_dependencia', frente)
        coautores = req_json.get('coautores') or []
        rol_skel = req_json.get('rol_skel', 'lider')
        tipo_actuacion = req_json.get('tipo_actuacion', 'Ajuste Técnico / Co-edición')
        resumen_cambio = req_json.get('resumen_cambio', 'Actualización colaborativa del documento.')
        version_actual = req_json.get('version_actual', 'v1.0')
        create_new = req_json.get('create_new', False)
        increment_version = req_json.get('increment_version', True)

        if isinstance(coautores, list) and len(coautores) > 0:
            autor = " · ".join([str(m.get("nombre", "") if isinstance(m, dict) else m).strip() for m in coautores if (m.get("nombre") if isinstance(m, dict) else m)]) or autor
            deps_uniq = []
            for m in coautores:
                d_str = str(m.get("dependencia", "") if isinstance(m, dict) else "").strip()
                if d_str and d_str not in deps_uniq:
                    deps_uniq.append(d_str)
            if deps_uniq:
                cargo_dependencia = " / ".join(deps_uniq)

        project = get_cc_project(inst_id)
        if "ai_history" not in project:
            project["ai_history"] = []

        now_iso = datetime.datetime.now().isoformat()

        def bump_version(ver_str):
            v = (ver_str or "v1.0").strip()
            if not v.lower().startswith("v"):
                v = "v" + v
            try:
                parts = v[1:].split(".")
                major = int(parts[0])
                minor = int(parts[1]) if len(parts) > 1 else 0
                return f"v{major}.{minor + 1}"
            except Exception:
                return "v1.1"

        target_doc_ref = None
        target_ver_ref = None
        target_idx = None

        if not create_new and item_id:
            found = False
            for idx_i, meta_item in enumerate(project["ai_history"]):
                if meta_item.get("id") == item_id:
                    item = get_cc_doc(inst_id, item_id, meta_doc=meta_item)
                    new_ver = bump_version(item.get("version_actual", version_actual)) if increment_version else (version_actual or item.get("version_actual", "v1.0"))
                    item["titulo"] = titulo
                    item["contenido"] = contenido
                    item["frente"] = frente
                    item["producto"] = producto
                    item["categoria"] = categoria
                    if codigo_doc:
                        item["codigo_doc"] = codigo_doc
                    item["requisito_id"] = requisito_id
                    item["fase"] = fase
                    item["estado_editorial"] = estado_editorial
                    item["version_actual"] = new_ver
                    item["fecha_modificacion"] = now_iso
                    item["autor"] = autor
                    item["cargo_dependencia"] = cargo_dependencia
                    item["rol_skel"] = rol_skel

                    if "bitacora_versiones" not in item or not isinstance(item["bitacora_versiones"], list):
                        item["bitacora_versiones"] = []
                    new_ver_entry = {
                        "version": new_ver,
                        "fecha": now_iso,
                        "autor": autor,
                        "cargo_dependencia": cargo_dependencia,
                        "coautores": coautores if isinstance(coautores, list) and len(coautores) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Co-Autor"}],
                        "rol_skel": rol_skel,
                        "fase": fase,
                        "tipo_actuacion": tipo_actuacion,
                        "resumen_cambio": resumen_cambio,
                        "contenido_snapshot": contenido
                    }
                    item["bitacora_versiones"].insert(0, new_ver_entry)
                    merge_team_members_into_doc(
                        item,
                        coautores if isinstance(coautores, list) and len(coautores) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Co-Autor"}],
                        default_rol="Co-Autor"
                    )
                    target_doc_ref = item
                    target_ver_ref = new_ver_entry
                    target_idx = idx_i
                    found = True
                    break

            if not found:
                create_new = True

        if create_new or not item_id:
            item_id = str(uuid.uuid4())
            if not codigo_doc:
                prod_prefix = (producto or "DOC").split()[0][:4].upper()
                codigo_doc = f"DOC-{prod_prefix}-{len(project['ai_history']) + 1:02d}"
            ver_init = version_actual or "v1.0"
            init_ver_entry = {
                "version": ver_init,
                "fecha": now_iso,
                "autor": autor,
                "cargo_dependencia": cargo_dependencia,
                "coautores": coautores if isinstance(coautores, list) and len(coautores) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Líder / Co-Autor"}],
                "rol_skel": rol_skel,
                "fase": fase,
                "tipo_actuacion": tipo_actuacion or "Redacción Inicial",
                "resumen_cambio": resumen_cambio or f"Creación inicial del documento: {titulo}",
                "contenido_snapshot": contenido
            }
            new_doc = {
                "id": item_id,
                "codigo_doc": codigo_doc,
                "titulo": titulo,
                "categoria": categoria,
                "fecha": now_iso,
                "fecha_modificacion": now_iso,
                "tipo": "collaborative_doc",
                "frente": frente,
                "producto": producto,
                "requisito_id": requisito_id,
                "fase": fase,
                "version_actual": ver_init,
                "estado_editorial": estado_editorial,
                "autor": autor,
                "cargo_dependencia": cargo_dependencia,
                "rol_skel": rol_skel,
                "tokens_est": 0,
                "contenido": contenido,
                "equipo_documento": [],
                "bitacora_versiones": [init_ver_entry],
                "aportes_equipo": [],
                "auditorias_ia": []
            }
            merge_team_members_into_doc(
                new_doc,
                coautores if isinstance(coautores, list) and len(coautores) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Líder / Co-Autor"}],
                default_rol="Líder / Co-Autor"
            )
            target_doc_ref = new_doc
            target_ver_ref = init_ver_entry
            target_idx = None

        # Persist physical .docx version into Supabase Storage ('evidencias' bucket) and link to requirement
        storage_url = None
        if target_doc_ref:
            storage_url = persist_doc_version_to_supabase_storage(inst_id, target_doc_ref, target_ver_ref, project)
            meta_saved = save_cc_doc(inst_id, target_doc_ref)
            if target_idx is not None:
                project["ai_history"][target_idx] = meta_saved
            else:
                project["ai_history"].insert(0, meta_saved)

        # Actualizar estado del producto vinculado sin duplicar cientos de KB en CC_PROJ
        for p in project.get("productos", []):
            if p.get("codigo") == producto:
                p["documento_contenido"] = ""
                if p.get("estado") == "Pendiente":
                    p["estado"] = "En Construcción"

        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "id": item_id,
            "storage_url": storage_url,
            "message": "Versión y trazabilidad de equipo guardadas en Supabase Database y Supabase Storage."
        })
    except Exception as e:
        print(f"[CC Save History] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def extract_rich_markdown_from_docx(file_bytes):
    """Extrae un documento .docx respetando el orden exacto de párrafos y tablas, negrillas, capítulos, artículos, considerandos y listas."""
    import re
    from docx.text.paragraph import Paragraph
    from docx.table import Table

    d_obj = docx.Document(io.BytesIO(file_bytes))
    blocks = []

    def format_para_with_inline_bold(para):
        if not para.runs:
            return para.text.strip()
        parts = []
        for r in para.runs:
            txt_r = r.text
            if not txt_r:
                continue
            if r.bold and txt_r.strip():
                lead = len(txt_r) - len(txt_r.lstrip())
                trail = len(txt_r) - len(txt_r.rstrip())
                core = txt_r.strip()
                parts.append(f"{txt_r[:lead]}**{core}**{txt_r[len(txt_r)-trail:] if trail else ''}")
            else:
                parts.append(txt_r)
        joined = "".join(parts).strip()
        # Colapsar negrillas adyacentes **a****b** -> **ab**
        joined = re.sub(r'\*\*\s*\*\*', ' ', joined)
        return joined

    raw_items = []
    for child in d_obj.element.body.iterchildren():
        tag = child.tag.split('}')[-1] if '}' in child.tag else child.tag
        if tag == 'p':
            p_obj = Paragraph(child, d_obj)
            plain = p_obj.text.strip()
            if plain:
                raw_items.append(('p', p_obj, plain))
        elif tag == 'tbl':
            t_obj = Table(child, d_obj)
            raw_items.append(('tbl', t_obj, ''))

    idx = 0
    total = len(raw_items)
    while idx < total:
        kind, obj, plain = raw_items[idx]
        if kind == 'tbl':
            tbl_lines = []
            for r_i, row in enumerate(obj.rows):
                raw_cells = [c.text.strip().replace('\n', ' ') for c in row.cells]
                # Evitar celdas duplicadas por celdas combinadas horizontalmente en Word
                dedup_cells = []
                for c_val in raw_cells:
                    if len(dedup_cells) > 0 and c_val == dedup_cells[-1] and len(raw_cells) > 4:
                        continue
                    dedup_cells.append(c_val)
                if not any(dedup_cells):
                    continue
                tbl_lines.append("| " + " | ".join(dedup_cells) + " |")
                if len(tbl_lines) == 1:
                    tbl_lines.append("| " + " | ".join(["---"] * len(dedup_cells)) + " |")
            if tbl_lines:
                blocks.append("\n".join(tbl_lines))
            idx += 1
            continue

        # Es un párrafo
        style_name = (obj.style.name if obj.style else "").lower()
        upper_p = plain.upper()

        # 1) Detectar CAPÍTULO / TÍTULO / SECCIÓN y unir con el subtítulo inmediatamente siguiente si está en mayúsculas
        if re.match(r'^(CAP[ÍI]TULO|T[ÍI]TULO|SECCI[ÓO]N)\s+[IVXLCDM0-9]+', upper_p) and len(plain) < 60:
            if idx + 1 < total and raw_items[idx + 1][0] == 'p':
                next_plain = raw_items[idx + 1][2]
                if len(next_plain) < 110 and (next_plain.isupper() or all(r.bold for r in raw_items[idx + 1][1].runs if r.text.strip())):
                    blocks.append(f"## 🏛️ {plain} — {next_plain}")
                    idx += 2
                    continue
            blocks.append(f"## 🏛️ {plain}")
            idx += 1
            continue

        # 2) Encabezados mayores de Actos Administrativos y Políticas
        if upper_p in [
            "CONSIDERANDO", "CONSIDERANDO:", "ACUERDA", "ACUERDA:", "RESUELVE", "RESUELVE:",
            "TABLA DE CONTENIDO", "PRESENTACIÓN", "INTRODUCCIÓN", "JUSTIFICACIÓN",
            "DISPOSICIONES GENERALES", "DISPOSICIONES TRANSITORIAS", "DISPOSICIONES FINALES"
        ]:
            blocks.append(f"## 📌 {plain}")
            idx += 1
            continue

        if re.match(r'^(ACUERDO|RESOLUCI[ÓO]N)\s+(DEL\s+CONSEJO|N\.?°|No\.?)', upper_p) and len(plain) < 90:
            blocks.append(f"## 📜 {plain}")
            idx += 1
            continue

        if re.match(r'^POR\s+(MEDIO\s+DEL\s+CUAL|EL\s+CUAL)\b', upper_p) and len(plain) < 280:
            blocks.append(f"> **{plain}**")
            idx += 1
            continue

        # 3) Artículos normativos
        art_match = re.match(r'^(ART[ÍI]CULO\s+(?:DE\s+APROBACI[ÓO]N|\d+[°º.]?)\s*[-.:]?\s*)(.*)$', plain, re.IGNORECASE)
        if art_match:
            art_prefix = art_match.group(1).strip()
            art_rest = art_match.group(2).strip()
            # Si la primera oración del artículo es el epígrafe en negrilla
            epigrafe_split = re.match(r'^([^.]{3,95}\.)\s+(.*)$', art_rest)
            if epigrafe_split:
                blocks.append(f"### ⚖️ {art_prefix} {epigrafe_split.group(1)}\n\n{epigrafe_split.group(2)}")
            else:
                blocks.append(f"### ⚖️ {art_prefix}\n\n{art_rest}" if len(art_rest) > 90 else f"### ⚖️ {plain}")
            idx += 1
            continue

        # 4) Parágrafos
        if re.match(r'^PAR[ÁA]GRAFO\b', upper_p):
            rich_p = format_para_with_inline_bold(obj)
            if not rich_p.startswith('**'):
                rich_p = re.sub(r'^(Par[áa]grafo\s*(?:transitorio|\d+)?[.:]?)', r'**\1**', plain, flags=re.IGNORECASE)
            blocks.append(f"> {rich_p}")
            idx += 1
            continue

        # 5) Considerandos ("Que, ...")
        if re.match(r'^Que,?\s+', plain):
            rich_q = format_para_with_inline_bold(obj)
            blocks.append(f"- {rich_q}")
            idx += 1
            continue

        # 6) Literales y numerales (a), b), i), ii), 1., 1.1.)
        lit_match = re.match(r'^([a-z]|[ivxlcdm]{1,5})\)\s+(.*)$', plain, re.IGNORECASE)
        if lit_match:
            blocks.append(f"- **{lit_match.group(1)})** {lit_match.group(2)}")
            idx += 1
            continue

        num_heading = re.match(r'^(\d+(?:\.\d+){0,2}\.?)\s+([A-ZÁÉÍÓÚÑ][^\n]{3,95})$', plain)
        if num_heading and len(plain) < 110 and not plain.endswith('.'):
            lvl = "###" if "." in num_heading.group(1).strip(".") else "##"
            blocks.append(f"{lvl} {plain}")
            idx += 1
            continue

        # 7) Estilos nativos de Word o líneas cortas en negrilla/mayúscula sostenida
        if "heading 1" in style_name or "título 1" in style_name:
            blocks.append(f"# {plain}")
        elif "heading 2" in style_name or "título 2" in style_name:
            blocks.append(f"## {plain}")
        elif "heading 3" in style_name or "título 3" in style_name:
            blocks.append(f"### {plain}")
        elif "list" in style_name or "viñeta" in style_name:
            blocks.append(f"- {format_para_with_inline_bold(obj)}")
        elif len(plain) < 95 and plain.isupper():
            blocks.append(f"### {plain}")
        elif len(plain) < 115 and obj.runs and all(r.bold for r in obj.runs if r.text.strip()):
            blocks.append(f"#### {plain}")
        else:
            blocks.append(format_para_with_inline_bold(obj))

        idx += 1

    return "\n\n".join(blocks).strip()


@cambio_caracter_bp.route('/api/cambio_caracter/doc/import_file', methods=['POST'])
def api_cc_doc_import_file():
    """Importa un archivo .docx o .pdf construido por el equipo y lo convierte en un documento colaborativo con trazabilidad."""
    try:
        inst_id = resolve_inst_id(request.form.get('inst_id'))
        titulo = (request.form.get('titulo') or '').strip()
        categoria = request.form.get('categoria', 'Políticas y Modelos')
        producto = request.form.get('producto', 'P5')
        frente = request.form.get('frente', 'Oferta y currículo')
        requisito_id = request.form.get('requisito_id', 'req_17')
        fase = request.form.get('fase', 'Fase III: Escenario y diseño')
        autor = request.form.get('autor', 'Equipo Técnico Institucional')
        cargo_dependencia = request.form.get('cargo_dependencia', frente)
        rol_skel = request.form.get('rol_skel', 'lider')
        resumen_cambio = request.form.get('resumen_cambio', 'Cargue e importación inicial de documento construido por el equipo para co-edición y verificación normativa.')
        direct_content = (request.form.get('contenido') or '').strip()
        equipo_json_str = (request.form.get('equipo_json') or '').strip()
        equipo_members = []
        if equipo_json_str:
            try:
                equipo_members = json.loads(equipo_json_str)
            except Exception:
                equipo_members = []
        if isinstance(equipo_members, list) and len(equipo_members) > 0:
            autor = " · ".join([str(m.get("nombre", "") if isinstance(m, dict) else m).strip() for m in equipo_members if (m.get("nombre") if isinstance(m, dict) else m)]) or autor
            deps_uniq = []
            for m in equipo_members:
                d_str = str(m.get("dependencia", "") if isinstance(m, dict) else "").strip()
                if d_str and d_str not in deps_uniq:
                    deps_uniq.append(d_str)
            if deps_uniq:
                cargo_dependencia = " / ".join(deps_uniq)

        file = request.files.get('file')
        extracted_md = ""
        saved_doc_path = None
        public_url = None

        if file and file.filename:
            ext = os.path.splitext(file.filename)[1].lower()
            if not titulo:
                titulo = os.path.splitext(file.filename)[0].replace('_', ' ')
            file_bytes = file.read()
            new_filename = f"collab_{uuid.uuid4()}{ext}"
            saved_doc_path = f"inst_{inst_id}/cambio_caracter/collab_docs/{new_filename}"
            file_options = {"content-type": file.content_type} if hasattr(file, 'content_type') else {}
            try:
                supabase.storage.from_('evidencias').upload(saved_doc_path, file_bytes, file_options=file_options)
                public_url = supabase.storage.from_('evidencias').get_public_url(saved_doc_path)
            except Exception as up_e:
                print(f"[CC Collab Import] Storage warning: {up_e}")

            if ext == '.docx':
                try:
                    extracted_md = extract_rich_markdown_from_docx(file_bytes)
                except Exception as docx_e:
                    print(f"[CC Rich DOCX Extract] Fallback: {docx_e}")
                    extracted_md = docx2txt.process(io.BytesIO(file_bytes))
            elif ext == '.doc':
                extracted_md = docx2txt.process(io.BytesIO(file_bytes))
            elif ext == '.pdf':
                reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
                pages_txt = []
                for idx_p, page in enumerate(reader.pages):
                    t = page.extract_text()
                    if t:
                        pages_txt.append(t.strip())
                extracted_md = "\n\n".join(pages_txt)
            elif ext in ['.md', '.txt']:
                extracted_md = file_bytes.decode('utf-8', errors='replace')
            else:
                return jsonify({"status": "error", "message": "Formato no soportado. Usa Word (.docx), PDF (.pdf) o Markdown (.md)."}), 400

        final_content = extracted_md or direct_content
        if not final_content:
            final_content = (
                f"# {titulo or 'Nuevo Documento Institucional'}\n\n"
                f"## 1. Propósito y Alcance Normativo (Ley 749 de 2002 / Decreto 2038 de 2023)\n"
                f"Documento en construcción colectiva por el frente **{frente}**.\n\n"
                f"## 2. Lineamientos y Articulado Institucional\n\n"
                f"## 3. Disposiciones de Implementación y Seguimiento\n"
            )

        if not titulo:
            titulo = "Documento Institucional Co-construido"

        project = get_cc_project(inst_id)
        if "ai_history" not in project:
            project["ai_history"] = []

        now_iso = datetime.datetime.now().isoformat()
        item_id = str(uuid.uuid4())
        prod_prefix = (producto or "DOC").split()[0][:4].upper()
        codigo_doc = f"DOC-{prod_prefix}-{len(project['ai_history']) + 1:02d}"

        new_doc = {
            "id": item_id,
            "codigo_doc": codigo_doc,
            "titulo": titulo,
            "categoria": categoria,
            "fecha": now_iso,
            "fecha_modificacion": now_iso,
            "tipo": "collaborative_doc",
            "frente": frente,
            "producto": producto,
            "requisito_id": requisito_id,
            "fase": fase,
            "version_actual": "v1.0",
            "estado_editorial": "En Construcción",
            "autor": autor,
            "cargo_dependencia": cargo_dependencia,
            "rol_skel": rol_skel,
            "tokens_est": 0,
            "contenido": final_content,
            "saved_doc_path": saved_doc_path,
            "original_file_url": public_url,
            "equipo_documento": [],
            "bitacora_versiones": [
                {
                    "version": "v1.0",
                    "fecha": now_iso,
                    "autor": autor,
                    "cargo_dependencia": cargo_dependencia,
                    "coautores": equipo_members if len(equipo_members) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Líder / Co-Autor"}],
                    "rol_skel": rol_skel,
                    "fase": fase,
                    "tipo_actuacion": "Importación de Documento Base" if (file and file.filename) else "Redacción Inicial",
                    "resumen_cambio": resumen_cambio,
                    "contenido_snapshot": final_content
                }
            ],
            "aportes_equipo": [],
            "auditorias_ia": []
        }

        merge_team_members_into_doc(
            new_doc,
            equipo_members if len(equipo_members) > 0 else [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Líder / Co-Autor"}],
            default_rol="Líder / Co-Autor"
        )
        persist_doc_version_to_supabase_storage(inst_id, new_doc, new_doc["bitacora_versiones"][0], project)
        meta_new_doc = save_cc_doc(inst_id, new_doc)
        project["ai_history"].insert(0, meta_new_doc)
        save_cc_project(inst_id, project)

        return jsonify({
            "status": "success",
            "id": item_id,
            "doc": new_doc,
            "message": "Documento incorporado exitosamente a la Mesa de Co-Construcción."
        })
    except Exception as e:
        print(f"[CC Import Doc] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/add_team_contribution', methods=['POST'])
def api_cc_doc_add_team_contribution():
    """Registra aportes de revisión del equipo, acuerdos de mesas de trabajo o avales colegiados con uno o varios integrantes."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        doc_id = data.get('doc_id')
        autor = (data.get('autor') or 'Integrante del Equipo').strip()
        cargo_dependencia = (data.get('cargo_dependencia') or 'Comité Técnico').strip()
        participantes = data.get('participantes') or []
        tipo = data.get('tipo', 'Aporte / Observación')
        seccion_referencia = (data.get('seccion_referencia') or 'General').strip()
        comentario = (data.get('comentario') or '').strip()
        nuevo_estado_editorial = data.get('nuevo_estado_editorial')

        if not doc_id or not comentario:
            return jsonify({"status": "error", "message": "Falta identificar el documento o el detalle del aporte."}), 400

        project = get_cc_project(inst_id)
        doc_idx = next((idx_d for idx_d, d in enumerate(project.get("ai_history", [])) if d.get("id") == doc_id), None)
        if doc_idx is None:
            return jsonify({"status": "error", "message": "Documento no encontrado"}), 404
        target_doc = get_cc_doc(inst_id, doc_id, meta_doc=project["ai_history"][doc_idx])

        if "aportes_equipo" not in target_doc or not isinstance(target_doc["aportes_equipo"], list):
            target_doc["aportes_equipo"] = []

        if isinstance(participantes, list) and len(participantes) > 0:
            autor = " · ".join([str(p.get("nombre", "") if isinstance(p, dict) else p).strip() for p in participantes if (p.get("nombre") if isinstance(p, dict) else p)]) or autor
            deps_uniq = []
            for p in participantes:
                d_str = str(p.get("dependencia", "") if isinstance(p, dict) else "").strip()
                if d_str and d_str not in deps_uniq:
                    deps_uniq.append(d_str)
            if deps_uniq:
                cargo_dependencia = " / ".join(deps_uniq)
        else:
            participantes = [{"nombre": autor, "dependencia": cargo_dependencia, "rol": "Participante Mesa"}]

        now_iso = datetime.datetime.now().isoformat()
        aporte_item = {
            "id": str(uuid.uuid4()),
            "fecha": now_iso,
            "autor": autor,
            "cargo_dependencia": cargo_dependencia,
            "participantes": participantes,
            "tipo": tipo,
            "seccion_referencia": seccion_referencia,
            "comentario": comentario,
            "estado": "Avalado" if "Aval" in tipo else "Registrado"
        }
        target_doc["aportes_equipo"].insert(0, aporte_item)
        merge_team_members_into_doc(target_doc, participantes, default_rol="Participante Mesa / Revisor")

        if nuevo_estado_editorial:
            target_doc["estado_editorial"] = nuevo_estado_editorial

        target_doc["fecha_modificacion"] = now_iso
        project["ai_history"][doc_idx] = save_cc_doc(inst_id, target_doc)
        save_cc_project(inst_id, project)

        return jsonify({
            "status": "success",
            "aporte": aporte_item,
            "equipo_documento": target_doc.get("equipo_documento", []),
            "estado_editorial": target_doc.get("estado_editorial"),
            "message": "Aporte de trabajo en equipo registrado en la bitácora del documento."
        })
    except Exception as e:
        print(f"[CC Add Contribution] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


# ==========================================================================================
# ACTAS INSTITUCIONALES DE MESAS DE TRABAJO (Evidencia formal ante Pares Académicos del MEN)
# ==========================================================================================

ACTA_TEXT_FIELDS = (
    "numero", "fecha", "hora_inicio", "hora_fin", "lugar", "modalidad", "convoca", "secretario",
    "objetivo", "orden_dia", "desarrollo", "conclusiones", "proxima_reunion", "observaciones",
    "brecha_id", "institucion_nombre", "proceso", "codigo_formato", "version_formato"
)


def _build_default_acta_from_aporte(project, target_doc, target_ap):
    """Genera una estructura base completa de acta institucional cuando el aporte aún no la ha personalizado."""
    target_doc = target_doc or {}
    target_ap = target_ap or {}
    fecha_raw = str(target_ap.get("fecha") or datetime.datetime.now().isoformat())
    fecha_fmt = fecha_raw[:10]

    # Asistentes tomados del aporte y/o del equipo del documento
    raw_parts = target_ap.get("participantes") or []
    asistentes = []
    seen = set()
    for p in raw_parts:
        if isinstance(p, dict):
            nom = str(p.get("nombre") or "").strip()
            if nom and nom.lower() not in seen:
                seen.add(nom.lower())
                asistentes.append({
                    "nombre": nom,
                    "cargo": str(p.get("rol") or "Participante Mesa / Revisor").strip(),
                    "dependencia": str(p.get("dependencia") or target_doc.get("frente") or "Vicerrectoría Académica").strip(),
                    "asistio": True
                })
    if not asistentes:
        for m in (target_doc.get("equipo_documento") or []):
            if isinstance(m, dict):
                nom = str(m.get("nombre") or "").strip()
                if nom and nom.lower() not in seen:
                    seen.add(nom.lower())
                    asistentes.append({
                        "nombre": nom,
                        "cargo": str(m.get("rol") or "Integrante del Equipo").strip(),
                        "dependencia": str(m.get("dependencia") or target_doc.get("frente") or "Vicerrectoría Académica").strip(),
                        "asistio": True
                    })
    if not asistentes:
        nom_aut = str(target_ap.get("autor") or target_doc.get("autor") or "Equipo Institucional").strip()
        asistentes.append({
            "nombre": nom_aut,
            "cargo": "Líder Técnico / Redactor",
            "dependencia": str(target_ap.get("cargo_dependencia") or target_doc.get("frente") or "Vicerrectoría Académica").strip(),
            "asistio": True
        })

    # Vincular automáticamente con la brecha más relevante del frente o requisito
    matched_brecha_id = ""
    frente_doc = target_doc.get("frente") or ""
    req_doc = target_doc.get("requisito_id") or ""
    for b in (project.get("brechas") or []):
        if isinstance(b, dict):
            if req_doc and b.get("requisito_id") == req_doc:
                matched_brecha_id = b.get("id", "")
                break
            if frente_doc and b.get("frente") == frente_doc and not matched_brecha_id:
                matched_brecha_id = b.get("id", "")

    secretario_default = asistentes[1]["nombre"] if len(asistentes) > 1 else (asistentes[0]["nombre"] if asistentes else "Secretaría Técnica")
    convoca_default = asistentes[0]["nombre"] if asistentes else (target_doc.get("cargo_dependencia") or "Vicerrectoría Académica")

    obj_text = (
        f"Revisar, concertar técnicamente y validar el documento institucional '{target_doc.get('codigo_doc', 'DOC')} - {target_doc.get('titulo', 'Documento Institucional')}' "
        f"en el Frente de {frente_doc or 'Calidad'}, asegurando la subsanación de brechas normativas conforme a la Ley 749 de 2002 y el Decreto 2038 de 2023."
    )
    desarrollo_text = (
        target_ap.get("comentario") or
        f"En sesión de mesa de trabajo participativa con los integrantes convocados se examinó el articulado y soportes del documento {target_doc.get('codigo_doc', '')}. "
        f"Se contrastaron los requisitos del MEN y se definieron los ajustes de fondo y forma requeridos."
    )
    conclusiones_text = (
        f"1. Se aprueba la concertación técnica de los aportes presentados en la sesión sobre el documento {target_doc.get('codigo_doc', '')}.\n"
        f"2. Se valida el cumplimiento de las condiciones normativas aplicables y el tratamiento de la brecha institucional correspondiente.\n"
        f"3. La mesa emite concepto favorable para la consolidación de la versión de entrega ante el par evaluador."
    )

    compromisos = [
        {
            "accion": f"Incorporar los acuerdos de la mesa en el texto oficial del documento {target_doc.get('codigo_doc', '')}",
            "responsable": convoca_default,
            "fecha": fecha_fmt
        },
        {
            "accion": "Verificar soportes probatorios y anexos de evidencia para el expediente de cambio de carácter",
            "responsable": secretario_default,
            "fecha": fecha_fmt
        }
    ]

    return {
        "numero": "",
        "fecha": fecha_fmt,
        "hora_inicio": "08:00 AM",
        "hora_fin": "10:30 AM",
        "lugar": "Sala de Juntas de Vicerrectoría / Sala Virtual Teams",
        "modalidad": "Híbrida (Presencial y Virtual)",
        "convoca": convoca_default,
        "secretario": secretario_default,
        "objetivo": normalize_intenalco_statute_terms(obj_text),
        "orden_dia": (
            "1. Verificación del quórum de integrantes de la mesa de trabajo.\n"
            "2. Presentación del documento objeto de revisión y marco normativo MEN.\n"
            "3. Análisis del estado de la brecha institucional y evidencias probatorias.\n"
            "4. Debate, aportes técnicos de los integrantes y concertación de ajustes.\n"
            "5. Definición de conclusiones, compromisos de cierre y firmas del acta."
        ),
        "desarrollo": normalize_intenalco_statute_terms(desarrollo_text),
        "conclusiones": normalize_intenalco_statute_terms(conclusiones_text),
        "proxima_reunion": "Según cronograma quincenal del plan de trabajo",
        "observaciones": "El acta reposa en el expediente digital co-construido en SIAC 360 como evidencia fehaciente de co-construcción participativa.",
        "brecha_id": matched_brecha_id,
        "institucion_nombre": "Institución Universitaria Simón Rodríguez – UNINTENALCO",
        "proceso": "Plan Estratégico de Redefinición a Institución Universitaria (Ley 749/2002 · Decreto 2038/2023)",
        "codigo_formato": "CC-FO-ACT-01",
        "version_formato": "01",
        "asistentes": asistentes,
        "compromisos": compromisos
    }


def _clean_acta_payload(acta_in, fallback_defaults=None):
    """Normaliza y limita el contenido editable del acta, apoyándose en defaults si vienen vacíos."""
    acta_in = acta_in if isinstance(acta_in, dict) else {}
    fallback = fallback_defaults or {}
    clean = {}
    for k in ACTA_TEXT_FIELDS:
        val = acta_in.get(k)
        if val is None or str(val).strip() == "":
            val = fallback.get(k, "")
        clean[k] = normalize_intenalco_statute_terms(str(val).strip())[:12000] if val is not None else ""

    raw_asist = acta_in.get("asistentes")
    if raw_asist is None or (isinstance(raw_asist, list) and len(raw_asist) == 0):
        raw_asist = fallback.get("asistentes") or []

    asistentes = []
    for a in (raw_asist or [])[:80]:
        if isinstance(a, dict) and str(a.get("nombre") or "").strip():
            asistentes.append({
                "nombre": str(a.get("nombre") or "").strip()[:200],
                "cargo": str(a.get("cargo") or "").strip()[:200],
                "dependencia": str(a.get("dependencia") or "").strip()[:200],
                "asistio": bool(a.get("asistio", True))
            })
    clean["asistentes"] = asistentes

    raw_comp = acta_in.get("compromisos")
    if raw_comp is None or (isinstance(raw_comp, list) and len(raw_comp) == 0):
        raw_comp = fallback.get("compromisos") or []

    compromisos = []
    for c in (raw_comp or [])[:60]:
        if isinstance(c, dict) and str(c.get("accion") or "").strip():
            compromisos.append({
                "accion": normalize_intenalco_statute_terms(str(c.get("accion") or "").strip()[:1000]),
                "responsable": str(c.get("responsable") or "").strip()[:200],
                "fecha": str(c.get("fecha") or "").strip()[:40]
            })
    clean["compromisos"] = compromisos
    return clean


def _find_doc_and_aporte(project, doc_id, aporte_id, inst_id=None):
    doc_idx = next((idx_d for idx_d, d in enumerate(project.get("ai_history") or []) if d.get("id") == doc_id), None)
    if doc_idx is None:
        return None, None
    meta_doc = project["ai_history"][doc_idx]
    target_doc = get_cc_doc(inst_id, doc_id, meta_doc=meta_doc) if inst_id is not None else meta_doc
    target_ap = next((a for a in (target_doc.get("aportes_equipo") or []) if a.get("id") == aporte_id), None)
    return target_doc, target_ap


def _persist_acta(project, target_doc, target_ap, acta_clean, user_name=""):
    """Guarda el acta en el aporte de la bitácora asignando un consecutivo institucional si no lo tiene."""
    prev = target_ap.get("acta") if isinstance(target_ap.get("acta"), dict) else {}
    if not acta_clean.get("numero"):
        if prev.get("numero"):
            acta_clean["numero"] = prev["numero"]
        else:
            consecutivo = int(project.get("acta_consecutivo") or 0) + 1
            project["acta_consecutivo"] = consecutivo
            acta_clean["numero"] = f"ACT-CC-{datetime.datetime.now().year}-{consecutivo:03d}"
    now_iso = datetime.datetime.now().isoformat()
    acta_clean["creada_en"] = prev.get("creada_en") or now_iso
    acta_clean["actualizada_en"] = now_iso
    acta_clean["actualizada_por"] = user_name or prev.get("actualizada_por") or "Equipo Institucional"
    target_ap["acta"] = acta_clean
    target_doc["fecha_modificacion"] = now_iso
    return acta_clean


def _get_acta_logo_source(inst_id, project):
    """Retorna el logo para el acta: personalizado del módulo o el registrado en la institución."""
    custom = project.get("acta_logo_data") if isinstance(project, dict) else None
    if custom:
        return custom
    try:
        inst_res = db_execute(
            lambda: supabase.table('institution').select("logo_url, name").eq("id", int(inst_id)).execute(),
            retries=2,
            label="cc_acta_logo_inst"
        )
        if inst_res.data and inst_res.data[0].get("logo_url"):
            return inst_res.data[0]["logo_url"]
    except Exception as e:
        print(f"[CC Acta Logo] Warning: {e}")
    return ""


def _logo_source_to_bytes(src):
    """Convierte un logo (data URL base64 o URL http) en bytes de imagen para python-docx."""
    if not src:
        return None
    try:
        if src.startswith("data:"):
            import base64
            b64 = src.split(",", 1)[1]
            return base64.b64decode(b64)
        if src.startswith("http"):
            import requests
            r = requests.get(src, timeout=8)
            if r.ok and r.content:
                return r.content
        local_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), src.lstrip("/"))
        if os.path.exists(local_path):
            with open(local_path, "rb") as f:
                return f.read()
    except Exception as e:
        print(f"[CC Acta Logo Bytes] Warning: {e}")
    return None


@cambio_caracter_bp.route('/api/cambio_caracter/acta_logo', methods=['GET', 'POST'])
def api_cc_acta_logo():
    """GET: logo vigente para actas. POST: establece un logo personalizado (data URL, máx. ~1.5 MB)."""
    try:
        if request.method == 'POST':
            data = request.json or {}
            inst_id = resolve_inst_id(data.get('inst_id'))
            logo_data = str(data.get('logo_data') or '')
            if logo_data and (not logo_data.startswith('data:image/') or len(logo_data) > 2_000_000):
                return jsonify({"status": "error", "message": "El logo debe ser una imagen (PNG/JPG) de máximo 1.5 MB."}), 400
            project = get_cc_project(inst_id)
            project["acta_logo_data"] = logo_data
            save_cc_project(inst_id, project)
            return jsonify({"status": "success", "logo": _get_acta_logo_source(inst_id, project)})
        inst_id = resolve_inst_id(request.args.get('inst_id'))
        project = get_cc_project(inst_id)
        inst_name = "Institución Universitaria Simón Rodríguez – UNINTENALCO"
        try:
            inst_res = db_execute(
                lambda: supabase.table('institution').select("name").eq("id", int(inst_id)).execute(),
                retries=2,
                label="cc_acta_inst_name"
            )
            if inst_res.data and inst_res.data[0].get("name"):
                inst_name = inst_res.data[0]["name"]
        except Exception:
            pass
        return jsonify({
            "status": "success",
            "logo": _get_acta_logo_source(inst_id, project),
            "institucion_nombre": inst_name,
            "acta_consecutivo": int(project.get("acta_consecutivo") or 0)
        })
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/acta/get', methods=['POST'])
def api_cc_doc_acta_get():
    """Obtiene el acta guardada o genera una propuesta institucional con los datos de la mesa y el documento."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        project = get_cc_project(inst_id)
        target_doc, target_ap = _find_doc_and_aporte(project, data.get('doc_id'), data.get('aporte_id'), inst_id=inst_id)
        if not target_ap:
            return jsonify({"status": "error", "message": "No se encontró el registro de la mesa en la bitácora."}), 404

        defaults = _build_default_acta_from_aporte(project, target_doc, target_ap)
        existing_acta = target_ap.get("acta")
        if existing_acta and isinstance(existing_acta, dict):
            acta_to_return = _clean_acta_payload(existing_acta, fallback_defaults=defaults)
            acta_to_return["numero"] = existing_acta.get("numero") or defaults["numero"]
        else:
            acta_to_return = defaults

        logo_src = _get_acta_logo_source(inst_id, project)
        brechas_list = [
            {
                "id": b.get("id"),
                "frente": b.get("frente"),
                "descripcion": b.get("descripcion", ""),
                "requisito_id": b.get("requisito_id", ""),
                "accion_propuesta": b.get("accion_propuesta", ""),
                "evidencia_faltante": b.get("evidencia_faltante", "")
            }
            for b in (project.get("brechas") or []) if isinstance(b, dict) and b.get("id")
        ]

        return jsonify({
            "status": "success",
            "acta": acta_to_return,
            "has_saved_acta": bool(existing_acta),
            "logo": logo_src,
            "brechas": brechas_list,
            "doc": {
                "id": target_doc.get("id"),
                "codigo_doc": target_doc.get("codigo_doc"),
                "titulo": target_doc.get("titulo"),
                "frente": target_doc.get("frente"),
                "equipo_documento": target_doc.get("equipo_documento") or []
            }
        })
    except Exception as e:
        print(f"[CC Acta Get] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/acta/save', methods=['POST'])
def api_cc_doc_acta_save():
    """Guarda (crea o actualiza) el acta institucional de una mesa de trabajo registrada en la bitácora."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        project = get_cc_project(inst_id)
        target_doc, target_ap = _find_doc_and_aporte(project, data.get('doc_id'), data.get('aporte_id'), inst_id=inst_id)
        if not target_ap:
            return jsonify({"status": "error", "message": "No se encontró el registro de la mesa en la bitácora."}), 404

        defaults = _build_default_acta_from_aporte(project, target_doc, target_ap)
        acta_clean = _clean_acta_payload(data.get('acta'), fallback_defaults=defaults)
        acta_saved = _persist_acta(project, target_doc, target_ap, acta_clean, data.get('user_name', ''))
        meta_doc = save_cc_doc(inst_id, target_doc)
        for idx_d, d in enumerate(project.get("ai_history") or []):
            if d.get("id") == target_doc.get("id"):
                project["ai_history"][idx_d] = meta_doc
                break
        save_cc_project(inst_id, project)
        return jsonify({"status": "success", "acta": acta_saved})
    except Exception as e:
        print(f"[CC Acta Save] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/acta/ai_draft', methods=['POST'])
def api_cc_doc_acta_ai_draft():
    """Propone con IA el desarrollo, las conclusiones y los compromisos del acta a partir del aporte y la brecha."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        project = get_cc_project(inst_id)
        target_doc, target_ap = _find_doc_and_aporte(project, data.get('doc_id'), data.get('aporte_id'), inst_id=inst_id)
        if not target_ap:
            return jsonify({"status": "error", "message": "No se encontró el registro de la mesa."}), 404

        brecha = next((b for b in (project.get("brechas") or []) if b.get("id") == data.get("brecha_id")), None) or {}
        participantes = ", ".join([
            f"{p.get('nombre', '')} ({p.get('dependencia', '')})" for p in (target_ap.get("participantes") or []) if isinstance(p, dict)
        ])
        prompt = f"""Eres secretario técnico de Institución Universitaria Simón Rodríguez – UNINTENALCO (máximo órgano: Consejo Directivo) en el proceso de cambio de carácter a Institución Universitaria (Ley 749/2002, Decreto 2038/2023).
Redacta en español formal el contenido de un ACTA DE MESA DE TRABAJO que sirva como evidencia ante pares académicos del MEN.

DOCUMENTO TRABAJADO: {target_doc.get('codigo_doc', '')} - {target_doc.get('titulo', '')} (Frente: {target_doc.get('frente', '')})
TIPO DE ACTUACIÓN: {target_ap.get('tipo', '')} | Sección referida: {target_ap.get('seccion_referencia', '')}
PARTICIPANTES: {participantes}
REGISTRO DE LA MESA: {target_ap.get('comentario', '')}
BRECHA ASOCIADA: {brecha.get('id', 'N/A')} - {brecha.get('descripcion', '')} | Tratamiento: {brecha.get('accion_propuesta', '')} | Evidencia faltante: {brecha.get('evidencia_faltante', '')}
NOTAS ADICIONALES DEL USUARIO: {str(data.get('notas') or '')[:3000]}

Responde ÚNICAMENTE con un JSON válido con esta estructura exacta:
{{"objetivo": "...", "orden_dia": "1. ...\\n2. ...", "desarrollo": "párrafos del desarrollo de la sesión", "conclusiones": "conclusiones numeradas respecto a la brecha", "compromisos": [{{"accion": "...", "responsable": "...", "fecha": "AAAA-MM-DD"}}]}}
No inventes cifras ni actos administrativos inexistentes; usa redacción institucional sobria."""
        raw = call_ai([{"role": "user", "content": prompt}], max_tokens=2500, temperature=0.3, inst_id=inst_id) or ""
        import re
        m = re.search(r'\{[\s\S]*\}', raw)
        if not m:
            return jsonify({"status": "error", "message": "La IA no devolvió un borrador válido. Intenta de nuevo."}), 502
        draft = json.loads(m.group(0))
        draft_clean = {
            "objetivo": normalize_intenalco_statute_terms(str(draft.get("objetivo") or "")),
            "orden_dia": normalize_intenalco_statute_terms(str(draft.get("orden_dia") or "")),
            "desarrollo": normalize_intenalco_statute_terms(str(draft.get("desarrollo") or "")),
            "conclusiones": normalize_intenalco_statute_terms(str(draft.get("conclusiones") or "")),
            "compromisos": [
                {"accion": normalize_intenalco_statute_terms(str(c.get("accion") or "")), "responsable": str(c.get("responsable") or ""), "fecha": str(c.get("fecha") or "")}
                for c in (draft.get("compromisos") or []) if isinstance(c, dict)
            ]
        }
        return jsonify({"status": "success", "draft": draft_clean})
    except Exception as e:
        print(f"[CC Acta AI Draft] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def _docx_shade_cell(cell, hex_fill):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear')
    shd.set(qn('w:color'), 'auto')
    shd.set(qn('w:fill'), hex_fill)
    tc_pr.append(shd)


def _docx_cell_text(cell, text, bold=False, size=9.5, color=None, align=None, italic=False):
    cell.text = ""
    para = cell.paragraphs[0]
    lines = str(text or "").split("\n")
    for i, line in enumerate(lines):
        run = para.add_run(line)
        run.font.name = 'Calibri'
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.italic = italic
        if color:
            run.font.color.rgb = color
        if i < len(lines) - 1:
            run.add_break()
    if align is not None:
        para.alignment = align
    para.paragraph_format.space_after = Pt(1)
    return para


def _docx_section_title(doc, text):
    tbl = doc.add_table(rows=1, cols=1)
    tbl.style = 'Table Grid'
    cell = tbl.cell(0, 0)
    _docx_shade_cell(cell, "1E1B4B")
    _docx_cell_text(cell, text.upper(), bold=True, size=10, color=RGBColor(255, 255, 255))
    return tbl


def _docx_text_block(doc, text):
    tbl = doc.add_table(rows=1, cols=1)
    tbl.style = 'Table Grid'
    cell = tbl.cell(0, 0)
    cell.text = ""
    paras = [p for p in str(text or "").split("\n")] or [""]
    first = True
    for ptxt in paras:
        para = cell.paragraphs[0] if first else cell.add_paragraph()
        first = False
        parts = ptxt.split("**")
        for i, part in enumerate(parts):
            if not part:
                continue
            run = para.add_run(part)
            run.font.name = 'Calibri'
            run.font.size = Pt(10)
            run.font.bold = (i % 2 == 1)
        para.paragraph_format.space_after = Pt(2)
        para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    doc.add_paragraph().paragraph_format.space_after = Pt(2)
    return tbl


def build_acta_docx(project, target_doc, target_ap, acta, logo_bytes=None):
    """Construye el Acta de Reunión de Mesa de Trabajo en formato Word institucional, editable y con espacios para firmas."""
    doc = docx.Document()
    for section in doc.sections:
        section.top_margin = Inches(0.7)
        section.bottom_margin = Inches(0.7)
        section.left_margin = Inches(0.85)
        section.right_margin = Inches(0.85)

    style = doc.styles['Normal']
    style.font.name = 'Calibri'
    style.font.size = Pt(10)

    inst_name = acta.get("institucion_nombre") or "Institución Universitaria Simón Rodríguez – UNINTENALCO"
    navy = RGBColor(30, 27, 75)
    slate = RGBColor(71, 85, 105)

    # ---------- ENCABEZADO INSTITUCIONAL (se repite en cada página) ----------
    header = doc.sections[0].header
    header.is_linked_to_previous = False
    h_tbl = header.add_table(rows=3, cols=3, width=Inches(6.8))
    h_tbl.style = 'Table Grid'
    h_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    logo_cell = h_tbl.cell(0, 0).merge(h_tbl.cell(2, 0))
    title_cell = h_tbl.cell(0, 1).merge(h_tbl.cell(2, 1))
    logo_cell.text = ""
    lp = logo_cell.paragraphs[0]
    lp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if logo_bytes:
        try:
            lp.add_run().add_picture(io.BytesIO(logo_bytes), width=Inches(1.15))
        except Exception as img_e:
            print(f"[CC Acta] Logo no insertable: {img_e}")
            r = lp.add_run(inst_name.split()[0])
            r.font.bold = True
            r.font.size = Pt(12)
            r.font.color.rgb = navy
    else:
        r = lp.add_run(inst_name.split()[0])
        r.font.bold = True
        r.font.size = Pt(12)
        r.font.color.rgb = navy

    title_cell.text = ""
    tp = title_cell.paragraphs[0]
    tp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r1 = tp.add_run(inst_name.upper())
    r1.font.bold = True
    r1.font.size = Pt(11)
    r1.font.color.rgb = navy
    tp2 = title_cell.add_paragraph()
    tp2.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r2 = tp2.add_run("ACTA DE REUNIÓN – MESA DE TRABAJO")
    r2.font.bold = True
    r2.font.size = Pt(12)
    tp3 = title_cell.add_paragraph()
    tp3.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r3 = tp3.add_run(acta.get("proceso") or "Proceso de Cambio de Carácter a Institución Universitaria")
    r3.font.size = Pt(8.5)
    r3.font.italic = True
    r3.font.color.rgb = slate

    _docx_cell_text(h_tbl.cell(0, 2), f"Código: {acta.get('codigo_formato') or 'CC-FO-ACT-01'}", size=8)
    _docx_cell_text(h_tbl.cell(1, 2), f"Versión: {acta.get('version_formato') or '01'}", size=8)
    _docx_cell_text(h_tbl.cell(2, 2), f"Acta N.º: {acta.get('numero') or ''}", bold=True, size=8)
    for row in h_tbl.rows:
        row.cells[0].width = Inches(1.5)
        row.cells[1].width = Inches(3.7)
        row.cells[2].width = Inches(1.6)

    footer = doc.sections[0].footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fr = fp.add_run(f"{inst_name} · Acta {acta.get('numero') or ''} · Documento generado en SIAC 360 como evidencia del proceso de cambio de carácter")
    fr.font.size = Pt(7.5)
    fr.font.italic = True
    fr.font.color.rgb = RGBColor(148, 163, 184)

    # ---------- 1. DATOS GENERALES ----------
    _docx_section_title(doc, "1. Datos generales de la reunión")
    g_tbl = doc.add_table(rows=4, cols=4)
    g_tbl.style = 'Table Grid'
    rows_data = [
        ("Fecha", acta.get("fecha"), "Hora", f"{acta.get('hora_inicio') or ''} – {acta.get('hora_fin') or ''}"),
        ("Lugar", acta.get("lugar"), "Modalidad", acta.get("modalidad")),
        ("Convoca / Preside", acta.get("convoca"), "Secretario(a)", acta.get("secretario")),
        ("Documento trabajado", f"{target_doc.get('codigo_doc', '')} · {target_doc.get('titulo', '')}", "Frente", target_doc.get("frente", "")),
    ]
    for r_i, (l1, v1, l2, v2) in enumerate(rows_data):
        cells = g_tbl.rows[r_i].cells
        _docx_shade_cell(cells[0], "EEF2FF")
        _docx_shade_cell(cells[2], "EEF2FF")
        _docx_cell_text(cells[0], l1, bold=True, size=9, color=navy)
        _docx_cell_text(cells[1], v1 or "", size=9.5)
        _docx_cell_text(cells[2], l2, bold=True, size=9, color=navy)
        _docx_cell_text(cells[3], v2 or "", size=9.5)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)

    # ---------- 2. OBJETIVO ----------
    _docx_section_title(doc, "2. Objetivo de la reunión")
    _docx_text_block(doc, acta.get("objetivo"))

    # ---------- 3. BRECHA ----------
    brecha = next((b for b in (project.get("brechas") or []) if b.get("id") == acta.get("brecha_id")), None)
    _docx_section_title(doc, "3. Brecha institucional abordada")
    if brecha:
        b_tbl = doc.add_table(rows=0, cols=2)
        b_tbl.style = 'Table Grid'
        req_title = ""
        req_obj = next((r for r in REQUISITOS if r.get("id") == brecha.get("requisito_id")), None)
        if req_obj:
            req_title = f"{req_obj['id'].upper()} · {req_obj.get('title', '')}"
        for lbl, val in [
            ("Código", brecha.get("id")),
            ("Frente / Área", brecha.get("frente")),
            ("Requisito MEN", req_title or brecha.get("requisito_id")),
            ("Fuente normativa", brecha.get("fuente_normativa")),
            ("Descripción de la brecha", brecha.get("descripcion")),
            ("Evidencia faltante", brecha.get("evidencia_faltante")),
            ("Tratamiento propuesto", brecha.get("accion_propuesta")),
            ("Prioridad / Estado", f"{brecha.get('prioridad', '')} / {brecha.get('estado', '')}"),
            ("Responsable", brecha.get("responsable")),
        ]:
            if not val:
                continue
            rc = b_tbl.add_row().cells
            _docx_shade_cell(rc[0], "F1F5F9")
            _docx_cell_text(rc[0], lbl, bold=True, size=9, color=navy)
            _docx_cell_text(rc[1], val, size=9.5)
            rc[0].width = Inches(1.9)
            rc[1].width = Inches(4.9)
        doc.add_paragraph().paragraph_format.space_after = Pt(2)
    else:
        _docx_text_block(doc, "La sesión no se asoció a una brecha específica de la matriz institucional.")

    # ---------- 4. ASISTENTES ----------
    asistentes = acta.get("asistentes") or []
    _docx_section_title(doc, f"4. Integrantes de la mesa ({len(asistentes)})")
    a_tbl = doc.add_table(rows=1, cols=5)
    a_tbl.style = 'Table Grid'
    for i, h in enumerate(["N.º", "Nombre", "Cargo / Rol", "Dependencia / Estamento", "Asistió"]):
        _docx_shade_cell(a_tbl.cell(0, i), "E0E7FF")
        _docx_cell_text(a_tbl.cell(0, i), h, bold=True, size=9, color=navy, align=WD_ALIGN_PARAGRAPH.CENTER)
    for idx_a, a in enumerate(asistentes, start=1):
        rc = a_tbl.add_row().cells
        _docx_cell_text(rc[0], str(idx_a), size=9, align=WD_ALIGN_PARAGRAPH.CENTER)
        _docx_cell_text(rc[1], a.get("nombre"), size=9.5)
        _docx_cell_text(rc[2], a.get("cargo"), size=9)
        _docx_cell_text(rc[3], a.get("dependencia"), size=9)
        _docx_cell_text(rc[4], "Sí" if a.get("asistio", True) else "No", size=9, align=WD_ALIGN_PARAGRAPH.CENTER)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)

    # ---------- 5-7. ORDEN DEL DÍA, DESARROLLO, CONCLUSIONES ----------
    _docx_section_title(doc, "5. Orden del día")
    _docx_text_block(doc, acta.get("orden_dia"))
    _docx_section_title(doc, "6. Desarrollo de la sesión")
    _docx_text_block(doc, acta.get("desarrollo"))
    _docx_section_title(doc, "7. Conclusiones respecto a la brecha")
    _docx_text_block(doc, acta.get("conclusiones"))

    # ---------- 8. COMPROMISOS ----------
    compromisos = acta.get("compromisos") or []
    _docx_section_title(doc, "8. Compromisos y tareas")
    c_tbl = doc.add_table(rows=1, cols=4)
    c_tbl.style = 'Table Grid'
    for i, h in enumerate(["N.º", "Compromiso / Acción", "Responsable", "Fecha límite"]):
        _docx_shade_cell(c_tbl.cell(0, i), "E0E7FF")
        _docx_cell_text(c_tbl.cell(0, i), h, bold=True, size=9, color=navy, align=WD_ALIGN_PARAGRAPH.CENTER)
    if compromisos:
        for idx_c, c in enumerate(compromisos, start=1):
            rc = c_tbl.add_row().cells
            _docx_cell_text(rc[0], str(idx_c), size=9, align=WD_ALIGN_PARAGRAPH.CENTER)
            _docx_cell_text(rc[1], c.get("accion"), size=9.5)
            _docx_cell_text(rc[2], c.get("responsable"), size=9)
            _docx_cell_text(rc[3], c.get("fecha"), size=9, align=WD_ALIGN_PARAGRAPH.CENTER)
    else:
        rc = c_tbl.add_row().cells
        _docx_cell_text(rc[1], "Sin compromisos registrados.", size=9, italic=True)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)

    if acta.get("proxima_reunion") or acta.get("observaciones"):
        _docx_section_title(doc, "9. Próxima reunión y observaciones")
        _docx_text_block(doc, "\n".join(filter(None, [
            f"**Próxima reunión:** {acta.get('proxima_reunion')}" if acta.get("proxima_reunion") else "",
            acta.get("observaciones") or ""
        ])))

    # ---------- FIRMAS ----------
    doc.add_paragraph().paragraph_format.space_after = Pt(4)
    _docx_section_title(doc, "Firmas de los integrantes de la mesa")
    p_note = doc.add_paragraph()
    rn = p_note.add_run("En constancia de lo tratado y acordado, firman quienes participaron en la sesión:")
    rn.font.size = Pt(9)
    rn.font.italic = True
    rn.font.color.rgb = slate

    firmantes = [a for a in asistentes if a.get("asistio", True)] or [{"nombre": "", "cargo": "", "dependencia": ""}]
    s_rows = (len(firmantes) + 1) // 2
    s_tbl = doc.add_table(rows=s_rows, cols=2)
    s_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, f in enumerate(firmantes):
        cell = s_tbl.cell(i // 2, i % 2)
        cell.text = ""
        sp = cell.paragraphs[0]
        sp.paragraph_format.space_before = Pt(30)
        sp.alignment = WD_ALIGN_PARAGRAPH.CENTER
        sp.add_run("_____________________________________").font.color.rgb = slate
        np_ = cell.add_paragraph()
        np_.alignment = WD_ALIGN_PARAGRAPH.CENTER
        rn1 = np_.add_run(f.get("nombre") or "Nombre:")
        rn1.font.bold = True
        rn1.font.size = Pt(9.5)
        cp_ = cell.add_paragraph()
        cp_.alignment = WD_ALIGN_PARAGRAPH.CENTER
        rc1 = cp_.add_run(" · ".join(filter(None, [f.get("cargo"), f.get("dependencia")])) or "Cargo / Dependencia")
        rc1.font.size = Pt(8.5)
        rc1.font.color.rgb = slate
        cp_.paragraph_format.space_after = Pt(10)

    out = io.BytesIO()
    doc.save(out)
    out.seek(0)
    return out


@cambio_caracter_bp.route('/api/cambio_caracter/doc/acta/word', methods=['POST'])
def api_cc_doc_acta_word():
    """Guarda el acta y descarga el Word institucional (editable) con logo y espacios para firmas."""
    try:
        payload = request.get_json(silent=True)
        if payload is None:
            payload = json.loads(request.form.get('payload') or '{}')
        inst_id = resolve_inst_id(payload.get('inst_id'))
        project = get_cc_project(inst_id)
        target_doc, target_ap = _find_doc_and_aporte(project, payload.get('doc_id'), payload.get('aporte_id'), inst_id=inst_id)
        if not target_ap:
            return jsonify({"status": "error", "message": "No se encontró el registro de la mesa."}), 404

        defaults = _build_default_acta_from_aporte(project, target_doc, target_ap)
        raw_acta = payload.get('acta') or target_ap.get('acta') or defaults
        acta_clean = _clean_acta_payload(raw_acta, fallback_defaults=defaults)
        acta_saved = _persist_acta(project, target_doc, target_ap, acta_clean, payload.get('user_name', ''))
        meta_doc = save_cc_doc(inst_id, target_doc)
        for idx_d, d in enumerate(project.get("ai_history") or []):
            if d.get("id") == target_doc.get("id"):
                project["ai_history"][idx_d] = meta_doc
                break
        save_cc_project(inst_id, project)

        logo_bytes = _logo_source_to_bytes(_get_acta_logo_source(inst_id, project))
        stream = build_acta_docx(project, target_doc, target_ap, acta_saved, logo_bytes)
        fname = f"Acta_{acta_saved.get('numero', 'Mesa')}_{datetime.datetime.now().strftime('%Y%m%d')}.docx".replace(" ", "_")
        return send_file(stream, as_attachment=True, download_name=fname,
                         mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    except Exception as e:
        print(f"[CC Acta Word] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/update_team', methods=['POST'])
def api_cc_doc_update_team():
    """Agrega o elimina integrantes del equipo de trabajo permanente asignado a un documento co-construido."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        doc_id = data.get('doc_id')
        action = data.get('action', 'add')  # 'add' o 'remove'
        if not doc_id:
            return jsonify({"status": "error", "message": "Falta seleccionar un documento."}), 400

        project = get_cc_project(inst_id)
        target_doc = next((d for d in project.get("ai_history", []) if d["id"] == doc_id), None)
        if not target_doc:
            return jsonify({"status": "error", "message": "Documento no encontrado."}), 404

        if "equipo_documento" not in target_doc or not isinstance(target_doc["equipo_documento"], list):
            target_doc["equipo_documento"] = []

        if action == 'add':
            nombre = (data.get('nombre') or '').strip()
            dependencia = (data.get('dependencia') or 'Equipo Institucional').strip()
            rol = (data.get('rol') or 'Co-Autor / Integrante').strip()
            if not nombre:
                return jsonify({"status": "error", "message": "Ingresa el nombre del integrante."}), 400
            merge_team_members_into_doc(target_doc, [{"nombre": nombre, "dependencia": dependencia, "rol": rol}], default_rol=rol)
        elif action == 'remove':
            member_id = data.get('member_id')
            target_doc["equipo_documento"] = [
                m for m in target_doc["equipo_documento"]
                if str(m.get("id")) != str(member_id) and str(m.get("nombre")) != str(member_id)
            ]

        target_doc["fecha_modificacion"] = datetime.datetime.now().isoformat()
        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "equipo_documento": target_doc["equipo_documento"]
        })
    except Exception as e:
        print(f"[CC Update Team] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/doc/ai_audit_compliance', methods=['POST'])
def api_cc_doc_ai_audit_compliance():
    """Evalúa un documento co-construido (ej. Modelo Pedagógico, Reglamentos) frente al requerimiento normativo MEN."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        doc_id = data.get('doc_id')
        contenido = (data.get('contenido') or '').strip()
        titulo = data.get('titulo', 'Documento Institucional')
        requisito_id = data.get('requisito_id', 'req_17')
        frente = data.get('frente', 'Oferta y currículo')
        producto = data.get('producto', 'P5')

        if not contenido:
            return jsonify({"status": "error", "message": "El documento está vacío. Escribe o importa contenido antes de auditarlo."}), 400

        project = get_cc_project(inst_id)
        doc_idx = next((idx_d for idx_d, d in enumerate(project.get("ai_history", [])) if d.get("id") == doc_id), None)
        target_doc = get_cc_doc(inst_id, doc_id, meta_doc=project["ai_history"][doc_idx]) if doc_idx is not None else None

        req_item = next((r for r in REQUISITOS if r['id'] == requisito_id), None)
        if not req_item:
            req_item = REQUISITOS[0]

        # Buscar requisitos complementarios del mismo factor/frente para un contraste integral
        related_reqs = [
            f"- [{r['id']}] {r['title']}: {r['desc']} (Exigencia: {r.get('evidencia_requerida', '')})"
            for r in REQUISITOS
            if r.get('factor') == req_item.get('factor') or frente.lower()[:8] in (r.get('eje', '') + ' ' + r.get('desc', '')).lower()
        ][:6]
        related_reqs_str = "\n".join(related_reqs)

        # Incluir resumen del trabajo en equipo del documento para que el Par IA también valore la construcción colectiva
        num_versiones = len(target_doc.get("bitacora_versiones", [])) if target_doc else 1
        num_aportes = len(target_doc.get("aportes_equipo", [])) if target_doc else 0
        autores_equipo = list({v.get("cargo_dependencia", "") for v in (target_doc.get("bitacora_versiones", []) if target_doc else []) if v.get("cargo_dependencia")})

        system_prompt = (
            "Eres el Par Académico Evaluador Coordinador designado por el Ministerio de Educación Nacional (MEN) y CONACES, "
            "experto en trámites de Cambio de Carácter Académico de Institución Técnica Profesional / Tecnológica a "
            "Institución Universitaria (Ley 30 de 1992, Ley 749 de 2002 Art. 13-15, Decreto 1075 de 2015, Decreto 1330 de 2019, "
            "Decreto 2038 de 2023 y Acuerdo CESU 01 de 2025). "
            "Tu misión es auditar con rigor técnico el documento institucional presentado por el equipo de Institución Universitaria Simón Rodríguez – UNINTENALCO "
            "y verificar si realmente cumple con el requerimiento normativo exigido para una Institución Universitaria. "
            "REGLA ESTATUTARIA OBLIGATORIA DE Institución Universitaria Simón Rodríguez – UNINTENALCO: Conforme al Estatuto General de Institución Universitaria Simón Rodríguez – UNINTENALCO "
            "(establecimiento público de educación superior), su máximo órgano colegiado de dirección y gobierno institucional es el "
            "**CONSEJO DIRECTIVO** (y en asuntos académicos el **CONSEJO ACADÉMICO**). En INTENALCO NO existe la figura de 'Consejo Superior'. "
            "Por lo tanto, el **Consejo Directivo** tiene plena competencia estatutaria y legal como máximo órgano de dirección para "
            "aprobar reformas estatutarias, el PEI, políticas, reglamentos y el inicio formal del cambio de carácter. "
            "NUNCA exijas ni señales como vacío la aprobación de un 'Consejo Superior'; refiere y verifica siempre al **Consejo Directivo** "
            "(o al Consejo Académico / Rectoría según corresponda). Asimismo, en el texto sugerido de articulado o acuerdos, utiliza "
            "exclusivamente **CONSEJO DIRECTIVO DE LA INSTITUCIÓN UNIVERSITARIA SIMÓN RODRÍGUEZ – UNINTENALCO**."
        )

        user_prompt = f"""
Audita el siguiente documento institucional construido en equipo:
- **Título del Documento:** {titulo}
- **Producto Asociado:** {producto} | **Frente:** {frente}
- **Requisito Normativo Principal Evaluado:** [{req_item.get('id')}] {req_item.get('title')}
  * Descripción normativa: {req_item.get('desc')}
  * Evidencia requerida por el MEN: {req_item.get('evidencia_requerida')}
  * Marco Legal: {req_item.get('ley')}
- **Criterios Normativos Concordantes del Frente:**
{related_reqs_str}
- **Trazabilidad de Construcción en Equipo Registrada:** {num_versiones} versión(es), {num_aportes} aporte(s)/mesa(s) registrados por: {', '.join(autores_equipo) or frente}.

CONTENIDO DEL DOCUMENTO A EVALUAR:
{contenido[:28000]}

Evalúa rigurosamente el documento de **Institución Universitaria Simón Rodríguez – UNINTENALCO** bajo la Metodología de las 6 Preguntas Institucionales y los estándares de visita de Pares del MEN.
Responde utilizando EXACTAMENTE estas tres etiquetas XML (NO envuelvas el dictamen ni el texto sugerido dentro de strings JSON):

<AUDIT_META_JSON>
{{
  "puntaje_cumplimiento": 85,
  "nivel_concepto": "Cumple Parcialmente (Avance Sólido)",
  "preguntas_6": {{
    "existe": true,
    "vigente": true,
    "aprobado": false,
    "pertinente": true,
    "aplica": true,
    "evidencia": true
  }},
  "fortalezas": [
    "Fortaleza específica 1 detectada en el texto frente a la norma...",
    "Fortaleza específica 2...",
    "Fortaleza específica 3..."
  ],
  "aspectos_por_mejorar": [
    "Brecha o aspecto que un Par Académico del MEN observaría en visita...",
    "Segundo aspecto por complementar para llegar al 100%..."
  ]
}}
</AUDIT_META_JSON>

<DICTAMEN_MARKDOWN>
### 1. Concepto General de Pertinencia Universitaria (Ley 749 / Dec. 2038)
Redacta aquí el análisis ejecutivo formal del Par Evaluador MEN sobre la coherencia, fundamentación normativa, pertinencia para Institución Universitaria y valoración del trabajo en equipo de Institución Universitaria Simón Rodríguez – UNINTENALCO.

### 2. Evaluación Detallada por Criterio Normativo y las 6 Preguntas
Detalla en viñetas o tabla el análisis de cada dimensión evaluada en el documento.

### 3. Recomendaciones Puntuales para Visita de Pares CONACES
Lista las recomendaciones concretas para alcanzar el 100% de cumplimiento.
</DICTAMEN_MARKDOWN>

<TEXTO_SUGERIDO_MARKDOWN>
### Propuesta de Articulado / Parágrafo Complementario Sugerido para Institución Universitaria Simón Rodríguez – UNINTENALCO
Redacta aquí el texto normativo o técnico exacto (artículos, parágrafos o tabla de indicadores) listo para insertar en el documento y subsanar los vacíos detectados.
</TEXTO_SUGERIDO_MARKDOWN>
"""

        ai_response = call_ai([
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt}
        ], max_tokens=24000, temperature=0.25, inst_id=inst_id)

        import re
        parsed = {
            "puntaje_cumplimiento": 82,
            "nivel_concepto": "Cumple Parcialmente (Avance Sólido)",
            "preguntas_6": {"existe": True, "vigente": True, "aprobado": False, "pertinente": True, "aplica": True, "evidencia": True},
            "fortalezas": ["El documento desarrolla la estructura normativa y conceptual requerida para el cambio de carácter a Institución Universitaria."],
            "aspectos_por_mejorar": ["Reforzar la evidencia de acto administrativo de aprobación definitiva e indicadores anuales verificables."],
            "texto_sugerido": "",
            "dictamen_markdown": ""
        }

        meta_match = re.search(r'<AUDIT_META_JSON>([\s\S]*?)</AUDIT_META_JSON>', ai_response, re.IGNORECASE)
        if meta_match:
            meta_raw = meta_match.group(1).strip()
            meta_raw = re.sub(r'^```(?:json)?\s*', '', meta_raw).strip()
            meta_raw = re.sub(r'\s*```$', '', meta_raw).strip()
            try:
                meta_obj = json.loads(meta_raw)
                if isinstance(meta_obj, dict):
                    parsed.update(meta_obj)
            except Exception as meta_e:
                print("[CC Audit Meta JSON warning]:", meta_e)

        dict_match = re.search(r'<DICTAMEN_MARKDOWN>([\s\S]*?)(?:</DICTAMEN_MARKDOWN>|<TEXTO_SUGERIDO_MARKDOWN>|$)', ai_response, re.IGNORECASE)
        if dict_match:
            parsed["dictamen_markdown"] = dict_match.group(1).strip()

        sug_match = re.search(r'<TEXTO_SUGERIDO_MARKDOWN>([\s\S]*?)(?:</TEXTO_SUGERIDO_MARKDOWN>|$)', ai_response, re.IGNORECASE)
        if sug_match:
            parsed["texto_sugerido"] = sug_match.group(1).strip()

        # Fallback por si devolvió JSON tradicional sin etiquetas XML
        if not parsed.get("dictamen_markdown"):
            match = re.search(r'```(?:json)?\s*(.*?)\s*```', ai_response, re.DOTALL)
            json_str = match.group(1) if match else ai_response.strip().strip('`')
            if json_str.startswith('json'):
                json_str = json_str[4:].strip()
            try:
                legacy_obj = json.loads(json_str)
                if isinstance(legacy_obj, dict):
                    parsed.update(legacy_obj)
            except Exception:
                # Rescatar campos individuales por regex si el JSON quedó truncado
                sc_m = re.search(r'"puntaje_cumplimiento"\s*:\s*(\d+)', json_str)
                if sc_m:
                    parsed["puntaje_cumplimiento"] = int(sc_m.group(1))
                nc_m = re.search(r'"nivel_concepto"\s*:\s*"([^"]+)"', json_str)
                if nc_m:
                    parsed["nivel_concepto"] = nc_m.group(1)
                dm_m = re.search(r'"dictamen_markdown"\s*:\s*"([\s\S]*?)(?:"\s*\}|$)', json_str)
                if dm_m:
                    parsed["dictamen_markdown"] = dm_m.group(1).replace('\\n', '\n').replace('\\"', '"')
                else:
                    parsed["dictamen_markdown"] = (
                        "### Dictamen Técnico del Par Evaluador MEN\n\n"
                        f"El documento **{titulo}** presenta un avance sólido (**{parsed['puntaje_cumplimiento']}%**) frente a los lineamientos de la Ley 749 de 2002 y el Decreto 2038 de 2023 para **Institución Universitaria Simón Rodríguez – UNINTENALCO**."
                    )

        now_iso = datetime.datetime.now().isoformat()
        audit_record = {
            "id": str(uuid.uuid4()),
            "fecha": now_iso,
            "version_evaluada": target_doc.get("version_actual", "v1.0") if target_doc else "v1.0",
            "requisito_id": req_item.get("id"),
            "requisito_titulo": f"{req_item.get('id').upper()} - {req_item.get('title')}",
            "puntaje_cumplimiento": int(parsed.get("puntaje_cumplimiento", 80)),
            "nivel_concepto": parsed.get("nivel_concepto", "Evaluado"),
            "preguntas_6": parsed.get("preguntas_6", {}),
            "fortalezas": [normalize_intenalco_statute_terms(str(f)) for f in (parsed.get("fortalezas") or [])],
            "aspectos_por_mejorar": [normalize_intenalco_statute_terms(str(a)) for a in (parsed.get("aspectos_por_mejorar") or [])],
            "texto_sugerido": normalize_intenalco_statute_terms(parsed.get("texto_sugerido", "")),
            "dictamen_markdown": normalize_intenalco_statute_terms(parsed.get("dictamen_markdown", ""))
        }

        if target_doc:
            if "auditorias_ia" not in target_doc or not isinstance(target_doc["auditorias_ia"], list):
                target_doc["auditorias_ia"] = []
            target_doc["auditorias_ia"].insert(0, audit_record)
            target_doc["ultimo_puntaje_ia"] = audit_record["puntaje_cumplimiento"]
            meta_updated = save_cc_doc(inst_id, target_doc)
            if doc_idx is not None:
                project["ai_history"][doc_idx] = meta_updated

        # Actualizar también las 6 preguntas del requisito en la matriz si aplica
        rid = req_item.get("id")
        if rid and rid in project.get("requisitos", {}) and parsed.get("preguntas_6"):
            project["requisitos"][rid]["preguntas_6"] = parsed["preguntas_6"]
            if audit_record["puntaje_cumplimiento"] >= 85:
                project["requisitos"][rid]["status"] = "Completado"
            elif project["requisitos"][rid].get("status") == "Pendiente":
                project["requisitos"][rid]["status"] = "En Construcción"

        save_cc_project(inst_id, project)

        return jsonify({
            "status": "success",
            "audit": audit_record
        })
    except Exception as e:
        print(f"[CC AI Audit Doc] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def verify_cc_user_password(user_email, user_id, password):
    """Verifica la contraseña de acceso del usuario contra la tabla users de Supabase."""
    from werkzeug.security import check_password_hash
    pwd = str(password or '').strip()
    if not pwd:
        return False, None, "Debes ingresar tu contraseña de acceso para autorizar esta acción."

    email_clean = str(user_email or '').strip()
    user_record = None
    try:
        if email_clean:
            res = db_execute(
                lambda: supabase.table('users').select("*").ilike("email", email_clean).execute(),
                retries=2,
                label="verify_cc_pwd_email"
            )
            if res.data:
                user_record = res.data[0]
        if not user_record and user_id:
            try:
                res_id = db_execute(
                    lambda: supabase.table('users').select("*").eq("id", int(user_id)).execute(),
                    retries=2,
                    label="verify_cc_pwd_id"
                )
                if res_id.data:
                    user_record = res_id.data[0]
            except Exception:
                pass
    except Exception as e:
        print(f"[CC Verify Password] Error querying users: {e}")
        return False, None, "Error al consultar las credenciales del usuario."

    if not user_record:
        return False, None, "No se encontró el usuario activo para verificar la contraseña."

    pwd_hash = user_record.get('password_hash') or ''
    if pwd_hash and check_password_hash(pwd_hash, pwd):
        return True, user_record, None

    return False, None, "Contraseña de acceso incorrecta. Operación cancelada por seguridad."


def _purge_doc_storage_files(doc_obj):
    """Elimina físicamente de Supabase Storage los archivos asociados a un documento archivado."""
    if not isinstance(doc_obj, dict):
        return
    paths_to_remove = set()
    for k_p in ("supabase_storage_path", "storage_path", "saved_doc_path"):
        if doc_obj.get(k_p):
            paths_to_remove.add(doc_obj[k_p])
    for v in (doc_obj.get("bitacora_versiones") or []):
        if isinstance(v, dict) and v.get("storage_path"):
            paths_to_remove.add(v["storage_path"])
    if paths_to_remove:
        try:
            supabase.storage.from_('evidencias').remove(list(paths_to_remove))
        except Exception as st_e:
            print(f"[CC Purge Doc Storage] Warning: {st_e}")


def _remove_doc_and_storage_artifacts(project, doc_id, purge_storage=True, inst_id=None):
    """Desvincula un documento/análisis de ai_history, evidencias auto-vinculadas y referencias en brechas.
    Si purge_storage=False, conserva los archivos en Supabase Storage para la copia oculta del Administrador."""
    if not project or not doc_id:
        return None, {}
    meta_target = next((h for h in (project.get("ai_history") or []) if h.get("id") == doc_id), None)
    if not meta_target:
        return None, {}
    target = get_cc_doc(inst_id, doc_id, meta_doc=meta_target) if inst_id is not None else meta_target

    paths_to_match = set()
    for k_p in ("supabase_storage_path", "storage_path", "saved_doc_path"):
        if target.get(k_p):
            paths_to_match.add(target[k_p])
    for v in (target.get("bitacora_versiones") or []):
        if isinstance(v, dict) and v.get("storage_path"):
            paths_to_match.add(v["storage_path"])

    if purge_storage:
        _purge_doc_storage_files(target)

    if inst_id is not None:
        delete_cc_doc(inst_id, doc_id)

    detached_evidences = {}
    code_prefix = f"{target.get('codigo_doc', '')} - " if target.get("codigo_doc") else None
    for r_id, r_val in (project.get("requisitos") or {}).items():
        if isinstance(r_val, dict) and isinstance(r_val.get("evidences"), list):
            kept_ev = []
            removed_ev = []
            for ev in r_val["evidences"]:
                if ev.get("path") in paths_to_match or (code_prefix and str(ev.get("name", "")).startswith(code_prefix)):
                    removed_ev.append(ev)
                else:
                    kept_ev.append(ev)
            if removed_ev:
                detached_evidences[r_id] = removed_ev
            r_val["evidences"] = kept_ev

    for b in (project.get("brechas") or []):
        if isinstance(b, dict) and b.get("doc_solucion_id") == doc_id:
            b["doc_solucion_id"] = ""
            b["solucion_redactada"] = ""

    project["ai_history"] = [h for h in (project.get("ai_history") or []) if h.get("id") != doc_id]
    return target, detached_evidences


def _append_cc_deletion_audit_log(project, accion, item_type, codigo, titulo, frente, user_record, fallback_name="", fallback_role="", motivo=""):
    """Registra en el historial de auditoría del proyecto quién ejecutó una eliminación, copia oculta o restauración."""
    if "deletion_audit_log" not in project or not isinstance(project.get("deletion_audit_log"), list):
        project["deletion_audit_log"] = []
    now_iso = datetime.datetime.now().isoformat()
    u_name = (user_record.get("name") if isinstance(user_record, dict) else "") or fallback_name or (user_record.get("email") if isinstance(user_record, dict) else "Usuario")
    u_email = (user_record.get("email") if isinstance(user_record, dict) else "") or ""
    u_role = (user_record.get("role") if isinstance(user_record, dict) else "") or fallback_role or "lider"
    entry = {
        "log_id": f"audit_del_{int(datetime.datetime.now().timestamp() * 1000)}_{uuid.uuid4().hex[:4]}",
        "fecha": now_iso,
        "accion": accion,
        "item_type": item_type,
        "codigo": str(codigo or ""),
        "titulo": str(titulo or ""),
        "frente": str(frente or "General"),
        "usuario_id": user_record.get("id") if isinstance(user_record, dict) else None,
        "usuario_nombre": str(u_name),
        "usuario_email": str(u_email),
        "usuario_rol": str(u_role),
        "motivo": str(motivo or "Sin observación adicional")
    }
    project["deletion_audit_log"].insert(0, entry)
    return entry


@cambio_caracter_bp.route('/api/cambio_caracter/ai_history/delete', methods=['POST'])
def api_cc_ai_history_delete():
    """Solicita contraseña de acceso, registra el usuario que elimina y genera una copia oculta
    que solo puede ver y eliminar definitivamente el Administrador Institucional."""
    try:
        req_data = request.json or {}
        inst_id = resolve_inst_id(req_data.get('inst_id'))
        item_id = req_data.get('id')
        password = req_data.get('password', '')
        user_email = req_data.get('user_email', '')
        user_id = req_data.get('user_id')
        user_name = req_data.get('user_name', '')
        user_role = req_data.get('user_role', '')
        motivo = req_data.get('motivo', '').strip() or 'Documento o análisis con conflicto / ajuste requerido'

        ok_pwd, user_rec, err_msg = verify_cc_user_password(user_email, user_id, password)
        if not ok_pwd:
            return jsonify({"status": "error", "message": err_msg}), 403

        project = get_cc_project(inst_id)
        if "ai_history" not in project or not item_id:
            return jsonify({"status": "error", "message": "Documento no encontrado."}), 404

        target_doc, detached_evidences = _remove_doc_and_storage_artifacts(project, item_id, purge_storage=False, inst_id=inst_id)
        if not target_doc:
            return jsonify({"status": "error", "message": "El documento especificado ya no se encuentra en la lista activa."}), 404

        now_iso = datetime.datetime.now().isoformat()
        actor_name = user_rec.get("name") or user_name or user_rec.get("email") or "Usuario"
        actor_email = user_rec.get("email") or user_email
        actor_role = user_rec.get("role") or user_role or "lider"

        archive_entry = {
            "archive_id": f"arch_doc_{int(datetime.datetime.now().timestamp() * 1000)}_{uuid.uuid4().hex[:4]}",
            "item_type": "documento",
            "item_id": target_doc.get("id"),
            "codigo": target_doc.get("codigo_doc") or "DOC-IA",
            "titulo": target_doc.get("titulo") or "Documento / Análisis IA",
            "frente": target_doc.get("frente") or "General",
            "producto": target_doc.get("producto") or "",
            "requisito_id": target_doc.get("requisito_id") or "",
            "deleted_at": now_iso,
            "deleted_by_id": user_rec.get("id"),
            "deleted_by_name": actor_name,
            "deleted_by_email": actor_email,
            "deleted_by_role": actor_role,
            "motivo": motivo,
            "doc_snapshot": target_doc,
            "detached_evidences": detached_evidences
        }
        archive_data = get_cc_archive(inst_id)
        archive_data["hidden_deleted_archive"].insert(0, archive_entry)

        _append_cc_deletion_audit_log(
            archive_data,
            accion="Eliminado del expediente activo (Copia Oculta generada para Admin)",
            item_type="Documento / Análisis IA",
            codigo=archive_entry["codigo"],
            titulo=archive_entry["titulo"],
            frente=archive_entry["frente"],
            user_record=user_rec,
            fallback_name=user_name,
            fallback_role=user_role,
            motivo=motivo
        )

        save_cc_archive(inst_id, archive_data)
        project["hidden_deleted_count"] = len(archive_data["hidden_deleted_archive"])
        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "message": "El análisis fue retirado del expediente activo y resguardado en copia oculta para el Administrador Institucional.",
            "hidden_deleted_archive": archive_data["hidden_deleted_archive"],
            "deletion_audit_log": archive_data["deletion_audit_log"]
        })
    except Exception as e:
        print(f"[CC AI History Delete] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/brecha/save', methods=['POST'])
def api_cc_brecha_save():
    """Crea una nueva brecha o actualiza una existente (por índice o código) en la Matriz de Brechas."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        idx = data.get('index')
        brecha_payload = data.get('brecha') or {}

        codigo = str(brecha_payload.get('id') or '').strip()
        descripcion = str(brecha_payload.get('descripcion') or '').strip()
        if not codigo or not descripcion:
            return jsonify({"status": "error", "message": "El código y la descripción de la brecha son obligatorios."}), 400

        project = get_cc_project(inst_id)
        if "brechas" not in project or not isinstance(project["brechas"], list):
            project["brechas"] = []

        clean_brecha = {
            "id": codigo,
            "frente": str(brecha_payload.get("frente") or "Gobierno y normativa").strip(),
            "requisito_id": str(brecha_payload.get("requisito_id") or "").strip(),
            "fuente_normativa": str(brecha_payload.get("fuente_normativa") or "Ley 749/2002; Dec. 2038/2023").strip(),
            "descripcion": normalize_intenalco_statute_terms(descripcion),
            "evidencia_disponible": str(brecha_payload.get("evidencia_disponible") or "").strip(),
            "evidencia_faltante": normalize_intenalco_statute_terms(str(brecha_payload.get("evidencia_faltante") or "").strip()),
            "accion_propuesta": str(brecha_payload.get("accion_propuesta") or "Actualizar").strip(),
            "prioridad": str(brecha_payload.get("prioridad") or "Alta").strip(),
            "responsable": str(brecha_payload.get("responsable") or "Vicerrectoría Académica").strip(),
            "estado": str(brecha_payload.get("estado") or "En gestión").strip(),
            "plazo": str(brecha_payload.get("plazo") or "2027-01-31").strip(),
            "solucion_redactada": normalize_intenalco_statute_terms(str(brecha_payload.get("solucion_redactada") or "").strip()),
            "doc_solucion_id": str(brecha_payload.get("doc_solucion_id") or "").strip()
        }

        if isinstance(idx, int) and 0 <= idx < len(project["brechas"]):
            existing_b = project["brechas"][idx]
            if not clean_brecha["doc_solucion_id"] and existing_b.get("doc_solucion_id"):
                clean_brecha["doc_solucion_id"] = existing_b["doc_solucion_id"]
            if not clean_brecha["solucion_redactada"] and existing_b.get("solucion_redactada") and "solucion_redactada" not in brecha_payload:
                clean_brecha["solucion_redactada"] = existing_b["solucion_redactada"]
            project["brechas"][idx] = clean_brecha
        else:
            project["brechas"].append(clean_brecha)

        save_cc_project(inst_id, project)
        return jsonify({"status": "success", "brechas": project["brechas"]})
    except Exception as e:
        print(f"[CC Brecha Save] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/brecha/delete', methods=['POST'])
def api_cc_brecha_delete():
    """Solicita contraseña de acceso, registra el usuario que elimina la brecha y genera una copia oculta
    (incluyendo su documento/análisis IA vinculado) que solo puede ver y eliminar definitivamente el Administrador Institucional."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        idx = data.get('index')
        brecha_id = data.get('id')
        delete_linked_doc = data.get('delete_linked_doc', True)
        password = data.get('password', '')
        user_email = data.get('user_email', '')
        user_id = data.get('user_id')
        user_name = data.get('user_name', '')
        user_role = data.get('user_role', '')
        motivo = data.get('motivo', '').strip() or 'Brecha o análisis con conflicto / ajuste requerido'

        ok_pwd, user_rec, err_msg = verify_cc_user_password(user_email, user_id, password)
        if not ok_pwd:
            return jsonify({"status": "error", "message": err_msg}), 403

        project = get_cc_project(inst_id)
        brechas = project.get("brechas") or []

        target_b = None
        if isinstance(idx, int) and 0 <= idx < len(brechas):
            target_b = brechas.pop(idx)
        elif brecha_id:
            for i, b in enumerate(brechas):
                if b.get("id") == brecha_id:
                    target_b = brechas.pop(i)
                    break

        if not target_b:
            return jsonify({"status": "error", "message": "Brecha no encontrada."}), 404

        linked_docs_snapshots = []
        combined_detached_evidences = {}

        if delete_linked_doc:
            linked_doc_id = target_b.get("doc_solucion_id")
            if linked_doc_id:
                doc_snap, det_ev = _remove_doc_and_storage_artifacts(project, linked_doc_id, purge_storage=False, inst_id=inst_id)
                if doc_snap:
                    linked_docs_snapshots.append(doc_snap)
                    for r_k, ev_list in det_ev.items():
                        combined_detached_evidences.setdefault(r_k, []).extend(ev_list)
            b_code = target_b.get("id")
            if b_code:
                matching_docs = [
                    h.get("id") for h in (project.get("ai_history") or [])
                    if h.get("tipo") == "solve_brecha" and b_code in (h.get("titulo") or "")
                ]
                for m_id in matching_docs:
                    doc_snap, det_ev = _remove_doc_and_storage_artifacts(project, m_id, purge_storage=False, inst_id=inst_id)
                    if doc_snap:
                        linked_docs_snapshots.append(doc_snap)
                        for r_k, ev_list in det_ev.items():
                            combined_detached_evidences.setdefault(r_k, []).extend(ev_list)

        now_iso = datetime.datetime.now().isoformat()
        actor_name = user_rec.get("name") or user_name or user_rec.get("email") or "Usuario"
        actor_email = user_rec.get("email") or user_email
        actor_role = user_rec.get("role") or user_role or "lider"

        archive_entry = {
            "archive_id": f"arch_bre_{int(datetime.datetime.now().timestamp() * 1000)}_{uuid.uuid4().hex[:4]}",
            "item_type": "brecha",
            "item_id": target_b.get("id"),
            "codigo": target_b.get("id") or "BRE-CC",
            "titulo": target_b.get("descripcion") or "Brecha Institucional",
            "frente": target_b.get("frente") or "General",
            "requisito_id": target_b.get("requisito_id") or "",
            "deleted_at": now_iso,
            "deleted_by_id": user_rec.get("id"),
            "deleted_by_name": actor_name,
            "deleted_by_email": actor_email,
            "deleted_by_role": actor_role,
            "motivo": motivo,
            "brecha_snapshot": target_b,
            "linked_docs_snapshots": linked_docs_snapshots,
            "detached_evidences": combined_detached_evidences
        }
        archive_data = get_cc_archive(inst_id)
        archive_data["hidden_deleted_archive"].insert(0, archive_entry)

        _append_cc_deletion_audit_log(
            archive_data,
            accion="Eliminado del expediente activo (Copia Oculta generada para Admin)",
            item_type="Brecha + Análisis IA" if linked_docs_snapshots else "Brecha Institucional",
            codigo=archive_entry["codigo"],
            titulo=archive_entry["titulo"],
            frente=archive_entry["frente"],
            user_record=user_rec,
            fallback_name=user_name,
            fallback_role=user_role,
            motivo=motivo
        )

        save_cc_archive(inst_id, archive_data)
        project["brechas"] = brechas
        project["hidden_deleted_count"] = len(archive_data["hidden_deleted_archive"])
        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "brechas": project["brechas"],
            "hidden_deleted_archive": archive_data["hidden_deleted_archive"],
            "deletion_audit_log": archive_data["deletion_audit_log"]
        })
    except Exception as e:
        print(f"[CC Brecha Delete] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/admin/permanent_delete', methods=['POST'])
def api_cc_admin_permanent_delete():
    """Exclusivo para Administrador Institucional (inst_admin) y Superadministrador (admin):
    Verifica contraseña de administrador, destruye definitivamente la copia oculta y sus archivos en Storage,
    y deja constancia en el registro de auditoría."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        archive_id = data.get('archive_id')
        password = data.get('password', '')
        user_email = data.get('user_email', '')
        user_id = data.get('user_id')
        user_name = data.get('user_name', '')
        user_role = data.get('user_role', '')
        motivo = data.get('motivo', '').strip() or 'Depuración definitiva autorizada por Administrador Institucional'

        ok_pwd, user_rec, err_msg = verify_cc_user_password(user_email, user_id, password)
        if not ok_pwd:
            return jsonify({"status": "error", "message": err_msg}), 403

        db_role = (user_rec.get("role") or user_role or "").lower()
        if db_role not in ("admin", "inst_admin"):
            return jsonify({
                "status": "error",
                "message": "Acceso denegado: Solo el Administrador Institucional o el Superadministrador pueden eliminar definitivamente una copia oculta."
            }), 403

        archive_data = get_cc_archive(inst_id)
        archive_list = archive_data.get("hidden_deleted_archive") or []
        target_arch = next((a for a in archive_list if a.get("archive_id") == archive_id), None)
        if not target_arch:
            return jsonify({"status": "error", "message": "La copia oculta especificada no fue encontrada."}), 404

        if target_arch.get("doc_snapshot"):
            _purge_doc_storage_files(target_arch["doc_snapshot"])
        for d_snap in (target_arch.get("linked_docs_snapshots") or []):
            _purge_doc_storage_files(d_snap)

        archive_data["hidden_deleted_archive"] = [a for a in archive_list if a.get("archive_id") != archive_id]

        _append_cc_deletion_audit_log(
            archive_data,
            accion="Eliminación Definitiva Autorizada por Administrador",
            item_type="Documento / Análisis IA" if target_arch.get("item_type") == "documento" else "Brecha Institucional",
            codigo=target_arch.get("codigo", ""),
            titulo=target_arch.get("titulo", ""),
            frente=target_arch.get("frente", "General"),
            user_record=user_rec,
            fallback_name=user_name,
            fallback_role=db_role,
            motivo=motivo
        )

        save_cc_archive(inst_id, archive_data)
        project = get_cc_project(inst_id)
        project["hidden_deleted_count"] = len(archive_data["hidden_deleted_archive"])
        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "hidden_deleted_archive": archive_data["hidden_deleted_archive"],
            "deletion_audit_log": archive_data["deletion_audit_log"]
        })
    except Exception as e:
        print(f"[CC Admin Permanent Delete] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@cambio_caracter_bp.route('/api/cambio_caracter/admin/restore_deleted', methods=['POST'])
def api_cc_admin_restore_deleted():
    """Exclusivo para Administrador Institucional (inst_admin) y Superadministrador (admin):
    Restaura una copia oculta de vuelta al expediente activo (ai_history / brechas / requisitos)."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get('inst_id'))
        archive_id = data.get('archive_id')
        password = data.get('password', '')
        user_email = data.get('user_email', '')
        user_id = data.get('user_id')
        user_name = data.get('user_name', '')
        user_role = data.get('user_role', '')

        ok_pwd, user_rec, err_msg = verify_cc_user_password(user_email, user_id, password)
        if not ok_pwd:
            return jsonify({"status": "error", "message": err_msg}), 403

        db_role = (user_rec.get("role") or user_role or "").lower()
        if db_role not in ("admin", "inst_admin"):
            return jsonify({
                "status": "error",
                "message": "Acceso denegado: Solo el Administrador Institucional o el Superadministrador pueden restaurar copias ocultas."
            }), 403

        project = get_cc_project(inst_id)
        archive_data = get_cc_archive(inst_id)
        archive_list = archive_data.get("hidden_deleted_archive") or []
        target_arch = next((a for a in archive_list if a.get("archive_id") == archive_id), None)
        if not target_arch:
            return jsonify({"status": "error", "message": "La copia oculta especificada no fue encontrada."}), 404

        if target_arch.get("item_type") == "documento" and target_arch.get("doc_snapshot"):
            doc_snap = target_arch["doc_snapshot"]
            existing_ids = {h.get("id") for h in (project.get("ai_history") or [])}
            if doc_snap.get("id") not in existing_ids:
                meta_restored = save_cc_doc(inst_id, doc_snap)
                project.setdefault("ai_history", []).insert(0, meta_restored)
        elif target_arch.get("item_type") == "brecha" and target_arch.get("brecha_snapshot"):
            b_snap = target_arch["brecha_snapshot"]
            project.setdefault("brechas", []).append(b_snap)
            existing_ids = {h.get("id") for h in (project.get("ai_history") or [])}
            for d_snap in (target_arch.get("linked_docs_snapshots") or []):
                if isinstance(d_snap, dict) and d_snap.get("id") not in existing_ids:
                    meta_restored = save_cc_doc(inst_id, d_snap)
                    project.setdefault("ai_history", []).insert(0, meta_restored)

        det_ev = target_arch.get("detached_evidences") or {}
        if isinstance(det_ev, dict):
            for r_id, ev_list in det_ev.items():
                if r_id in (project.get("requisitos") or {}) and isinstance(ev_list, list):
                    curr_evs = project["requisitos"][r_id].setdefault("evidences", [])
                    curr_paths = {e.get("path") for e in curr_evs if isinstance(e, dict)}
                    for ev_item in ev_list:
                        if isinstance(ev_item, dict) and ev_item.get("path") not in curr_paths:
                            curr_evs.append(ev_item)

        archive_data["hidden_deleted_archive"] = [a for a in archive_list if a.get("archive_id") != archive_id]

        _append_cc_deletion_audit_log(
            archive_data,
            accion="Restaurado al Expediente Activo por Administrador",
            item_type="Documento / Análisis IA" if target_arch.get("item_type") == "documento" else "Brecha Institucional",
            codigo=target_arch.get("codigo", ""),
            titulo=target_arch.get("titulo", ""),
            frente=target_arch.get("frente", "General"),
            user_record=user_rec,
            fallback_name=user_name,
            fallback_role=db_role,
            motivo="Restauración de copia oculta autorizada por Administrador Institucional"
        )

        save_cc_archive(inst_id, archive_data)
        project["hidden_deleted_count"] = len(archive_data["hidden_deleted_archive"])
        save_cc_project(inst_id, project)
        return jsonify({
            "status": "success",
            "project": project,
            "hidden_deleted_archive": archive_data["hidden_deleted_archive"],
            "deletion_audit_log": archive_data["deletion_audit_log"]
        })
    except Exception as e:
        print(f"[CC Admin Restore Deleted] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

def set_docx_cell_bg(cell, hex_color):
    """Aplica sombreado de fondo XML a una celda de tabla en python-docx."""
    try:
        shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
        cell._tc.get_or_add_tcPr().append(shd)
    except Exception:
        pass


@cambio_caracter_bp.route('/api/cambio_caracter/download_word', methods=['POST'])
def api_cc_download_word():
    try:
        inst_id = resolve_inst_id(request.form.get('inst_id'))
        doc_id = request.form.get('doc_id', '')
        title = request.form.get('title', 'Documento Institucional - Cambio de Carácter')
        text = request.form.get('content', '')
        include_trace = request.form.get('include_traceability', '1') == '1'

        project = get_cc_project(inst_id)
        meta_doc = next((h for h in project.get("ai_history", []) if h.get("id") == doc_id), None)
        doc_item = get_cc_doc(inst_id, doc_id, meta_doc=meta_doc) if meta_doc else None
        if not text and doc_item:
            text = doc_item.get("contenido", "")

        frente_name = doc_item.get("frente", "General") if doc_item else "General"
        leader_name = doc_item.get("autor", "") if doc_item else ""
        clean_title = sanitize_institutional_human_authorship(title, frente_name, leader_name)
        clean_text = sanitize_institutional_human_authorship(text, frente_name, leader_name)

        doc = docx.Document()
        
        # Márgenes estándar oficiales (2.5 cm / 1 pulgada)
        for section in doc.sections:
            section.top_margin = Inches(1)
            section.bottom_margin = Inches(1)
            section.left_margin = Inches(1)
            section.right_margin = Inches(1)

        # Encabezado Institucional
        hdr_p = doc.add_paragraph()
        hdr_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        hdr_r1 = hdr_p.add_run("Institución Universitaria Simón Rodríguez – UNINTENALCO\n")
        hdr_r1.font.name = 'Calibri'
        hdr_r1.font.size = Pt(12)
        hdr_r1.font.bold = True
        hdr_r1.font.color.rgb = RGBColor(30, 58, 138)  # Navy #1E3A8A

        hdr_r2 = hdr_p.add_run("PROCESO DE REDEFINICIÓN Y CAMBIO DE CARÁCTER A INSTITUCIÓN UNIVERSITARIA\n")
        hdr_r2.font.name = 'Calibri'
        hdr_r2.font.size = Pt(9.5)
        hdr_r2.font.bold = True
        hdr_r2.font.color.rgb = RGBColor(71, 85, 105)

        hdr_r3 = hdr_p.add_run("Sistema de Aseguramiento de la Calidad (SIAC 360) · Expediente Técnico Colegiado")
        hdr_r3.font.name = 'Calibri'
        hdr_r3.font.size = Pt(8.5)
        hdr_r3.font.italic = True
        hdr_r3.font.color.rgb = RGBColor(100, 116, 139)
        hdr_p.paragraph_format.space_after = Pt(12)

        # Título principal del documento
        title_p = doc.add_paragraph()
        title_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        t_run = title_p.add_run(clean_title)
        t_run.font.name = 'Calibri'
        t_run.font.size = Pt(15)
        t_run.font.bold = True
        t_run.font.color.rgb = RGBColor(30, 58, 138)
        title_p.paragraph_format.space_after = Pt(3)

        sub_p = doc.add_paragraph()
        sub_p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        sub_r = sub_p.add_run("Documento Técnico Base para la Co-Creación y Trámite ante el Consejo Directivo")
        sub_r.font.name = 'Calibri'
        sub_r.font.size = Pt(9)
        sub_r.font.italic = True
        sub_r.font.color.rgb = RGBColor(100, 116, 139)
        sub_p.paragraph_format.space_after = Pt(10)

        # Ficha de Control Documental en tabla estilizada
        if doc_item:
            meta_table = doc.add_table(rows=2, cols=4)
            meta_table.style = 'Table Grid'
            meta_table.alignment = WD_TABLE_ALIGNMENT.CENTER
            meta_cells_r0 = [
                ("Código:", str(doc_item.get('codigo_doc', 'DOC-CC'))),
                ("Versión:", str(doc_item.get('version_actual', 'v1.0'))),
                ("Estado:", str(doc_item.get('estado_editorial', 'En Construcción'))),
                ("Producto Clave:", str(doc_item.get('producto', 'P5')))
            ]
            meta_cells_r1 = [
                ("Categoría:", str(doc_item.get('categoria', 'Políticas y Modelos'))),
                ("Frente Responsable:", str(doc_item.get('frente', 'Institucional'))),
                ("Requisito MEN:", str(doc_item.get('requisito_id', 'REQ-01')).upper()),
                ("Fase de Avance:", str(doc_item.get('fase', 'Fase III')))
            ]
            for c_i, (lbl, val) in enumerate(meta_cells_r0):
                c = meta_table.cell(0, c_i)
                set_docx_cell_bg(c, 'F1F5F9')
                p = c.paragraphs[0]
                p.paragraph_format.space_after = Pt(2)
                p.paragraph_format.space_before = Pt(2)
                r_lbl = p.add_run(lbl + " ")
                r_lbl.font.size = Pt(8)
                r_lbl.font.bold = True
                r_lbl.font.color.rgb = RGBColor(71, 85, 105)
                r_val = p.add_run(val)
                r_val.font.size = Pt(8)
                r_val.font.bold = True
                r_val.font.color.rgb = RGBColor(30, 41, 59)

            for c_i, (lbl, val) in enumerate(meta_cells_r1):
                c = meta_table.cell(1, c_i)
                set_docx_cell_bg(c, 'F8FAFC')
                p = c.paragraphs[0]
                p.paragraph_format.space_after = Pt(2)
                p.paragraph_format.space_before = Pt(2)
                r_lbl = p.add_run(lbl + " ")
                r_lbl.font.size = Pt(8)
                r_lbl.font.bold = True
                r_lbl.font.color.rgb = RGBColor(71, 85, 105)
                r_val = p.add_run(val)
                r_val.font.size = Pt(8)
                r_val.font.color.rgb = RGBColor(30, 41, 59)

            sp = doc.add_paragraph()
            sp.paragraph_format.space_after = Pt(8)

        # Parsear contenido mediante bloques estructurados
        blocks = parse_markdown_blocks(clean_text)
        for blk in blocks:
            b_type = blk.get('type')
            if b_type == 'h1':
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(14)
                p.paragraph_format.space_after = Pt(5)
                r = p.add_run(blk.get('text', '').replace('**', ''))
                r.font.name = 'Calibri'
                r.font.size = Pt(13)
                r.font.bold = True
                r.font.color.rgb = RGBColor(30, 58, 138)
            elif b_type == 'h2':
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(10)
                p.paragraph_format.space_after = Pt(4)
                r = p.add_run(blk.get('text', '').replace('**', ''))
                r.font.name = 'Calibri'
                r.font.size = Pt(11.5)
                r.font.bold = True
                r.font.color.rgb = RGBColor(49, 46, 129)
            elif b_type == 'h3':
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(8)
                p.paragraph_format.space_after = Pt(3)
                r = p.add_run(blk.get('text', '').replace('**', ''))
                r.font.name = 'Calibri'
                r.font.size = Pt(10.5)
                r.font.bold = True
                r.font.color.rgb = RGBColor(30, 41, 59)
            elif b_type == 'h4':
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(6)
                p.paragraph_format.space_after = Pt(2)
                r = p.add_run(blk.get('text', '').replace('**', ''))
                r.font.name = 'Calibri'
                r.font.size = Pt(10)
                r.font.bold = True
                r.font.color.rgb = RGBColor(71, 85, 105)
            elif b_type == 'bullet':
                p = doc.add_paragraph(style='List Bullet')
                p.paragraph_format.space_after = Pt(3)
                b_text = blk.get('text', '')
                parts = b_text.split('**')
                for idx_p, part in enumerate(parts):
                    if not part: continue
                    r = p.add_run(part)
                    r.font.name = 'Calibri'
                    r.font.size = Pt(10)
                    if idx_p % 2 == 1:
                        r.font.bold = True
            elif b_type == 'numbered':
                p = doc.add_paragraph(style='List Number')
                p.paragraph_format.space_after = Pt(3)
                b_text = f"{blk.get('num', '')}. {blk.get('text', '')}"
                parts = b_text.split('**')
                for idx_p, part in enumerate(parts):
                    if not part: continue
                    r = p.add_run(part)
                    r.font.name = 'Calibri'
                    r.font.size = Pt(10)
                    if idx_p % 2 == 1:
                        r.font.bold = True
            elif b_type == 'quote':
                p = doc.add_paragraph()
                p.paragraph_format.left_indent = Inches(0.4)
                p.paragraph_format.space_before = Pt(4)
                p.paragraph_format.space_after = Pt(4)
                r = p.add_run(blk.get('text', '').replace('**', ''))
                r.font.name = 'Calibri'
                r.font.size = Pt(9.5)
                r.font.italic = True
                r.font.color.rgb = RGBColor(71, 85, 105)
            elif b_type == 'hr':
                p = doc.add_paragraph()
                p.paragraph_format.space_before = Pt(4)
                p.paragraph_format.space_after = Pt(4)
                r = p.add_run("_______________________________________________________________________________")
                r.font.size = Pt(7)
                r.font.color.rgb = RGBColor(203, 213, 225)
            elif b_type == 'table':
                headers = blk.get('headers', [])
                rows = blk.get('rows', [])
                if headers:
                    t_doc = doc.add_table(rows=len(rows) + 1, cols=len(headers))
                    t_doc.style = 'Table Grid'
                    t_doc.alignment = WD_TABLE_ALIGNMENT.CENTER
                    # Encabezados de tabla
                    for c_idx, h_txt in enumerate(headers):
                        c = t_doc.cell(0, c_idx)
                        set_docx_cell_bg(c, '1E3A8A')
                        p = c.paragraphs[0]
                        p.paragraph_format.space_before = Pt(3)
                        p.paragraph_format.space_after = Pt(3)
                        r = p.add_run(h_txt.replace('**', ''))
                        r.font.name = 'Calibri'
                        r.font.size = Pt(8.5)
                        r.font.bold = True
                        r.font.color.rgb = RGBColor(255, 255, 255)
                    # Filas de datos
                    for r_idx, row_data in enumerate(rows):
                        bg_hex = 'F8FAFC' if r_idx % 2 == 1 else 'FFFFFF'
                        for c_idx, cell_txt in enumerate(row_data):
                            if c_idx < len(headers):
                                c = t_doc.cell(r_idx + 1, c_idx)
                                set_docx_cell_bg(c, bg_hex)
                                p = c.paragraphs[0]
                                p.paragraph_format.space_before = Pt(2)
                                p.paragraph_format.space_after = Pt(2)
                                r = p.add_run(cell_txt.replace('**', ''))
                                r.font.name = 'Calibri'
                                r.font.size = Pt(8.5)
                                r.font.color.rgb = RGBColor(30, 41, 59)
                    sp_tbl = doc.add_paragraph()
                    sp_tbl.paragraph_format.space_after = Pt(6)
            else:
                p = doc.add_paragraph()
                p.paragraph_format.line_spacing = 1.15
                p.paragraph_format.space_after = Pt(5)
                parts = blk.get('text', '').split('**')
                for i, part in enumerate(parts):
                    if not part: continue
                    r = p.add_run(part)
                    r.font.name = 'Calibri'
                    r.font.size = Pt(10)
                    if i % 2 == 1:
                        r.font.bold = True

        # ANEXO DE TRAZABILIDAD Y CO-CONSTRUCCIÓN INSTITUCIONAL
        if include_trace and doc_item:
            doc.add_page_break()
            
            anexo_p = doc.add_paragraph()
            anexo_p.paragraph_format.space_before = Pt(10)
            anexo_p.paragraph_format.space_after = Pt(3)
            r_anx = anexo_p.add_run("ANEXO DE TRAZABILIDAD Y CO-CONSTRUCCIÓN INSTITUCIONAL")
            r_anx.font.name = 'Calibri'
            r_anx.font.size = Pt(14)
            r_anx.font.bold = True
            r_anx.font.color.rgb = RGBColor(30, 58, 138)

            sub_anx = doc.add_paragraph()
            sub_anx.paragraph_format.space_after = Pt(8)
            r_sub_anx = sub_anx.add_run("Evidencia Documental de Autoría y Trabajo Colegiado para Pares Académicos del MEN")
            r_sub_anx.font.name = 'Calibri'
            r_sub_anx.font.size = Pt(9.5)
            r_sub_anx.font.italic = True
            r_sub_anx.font.color.rgb = RGBColor(71, 85, 105)

            intro_p = doc.add_paragraph()
            intro_p.paragraph_format.space_after = Pt(10)
            r_intro = intro_p.add_run(
                "El presente anexo certifica la formulación colegiada, el liderazgo técnico institucional, el control "
                "de versiones por dependencia y las sesiones de co-creación adelantadas por el equipo de INTENALCO "
                "EDUCACIÓN SUPERIOR en el marco de la redefinición a Institución Universitaria (Ley 749 de 2002 y Decreto 2038 de 2023)."
            )
            r_intro.font.name = 'Calibri'
            r_intro.font.size = Pt(9)
            r_intro.font.color.rgb = RGBColor(71, 85, 105)

            # 1. Tabla de Historial de Versiones
            h1_sec = doc.add_paragraph()
            h1_sec.paragraph_format.space_before = Pt(8)
            h1_sec.paragraph_format.space_after = Pt(4)
            r_h1 = h1_sec.add_run("1. Historial de Versiones y Co-Edición del Equipo Técnico")
            r_h1.font.bold = True
            r_h1.font.size = Pt(11)
            r_h1.font.color.rgb = RGBColor(30, 58, 138)

            versiones = doc_item.get("bitacora_versiones", [])
            if versiones:
                t_ver = doc.add_table(rows=1, cols=5)
                t_ver.style = 'Table Grid'
                t_ver.alignment = WD_TABLE_ALIGNMENT.CENTER
                hdrs = ["Versión", "Fecha", "Responsable / Co-Autor", "Cargo / Dependencia", "Actuación y Resumen del Aporte"]
                for idx_c, h_txt in enumerate(hdrs):
                    c = t_ver.cell(0, idx_c)
                    set_docx_cell_bg(c, '1E3A8A')
                    p = c.paragraphs[0]
                    p.paragraph_format.space_before = Pt(3)
                    p.paragraph_format.space_after = Pt(3)
                    r = p.add_run(h_txt)
                    r.font.bold = True
                    r.font.size = Pt(8)
                    r.font.color.rgb = RGBColor(255, 255, 255)
                for v_idx, v in enumerate(versiones):
                    row_cells = t_ver.add_row().cells
                    bg_hex = 'F8FAFC' if v_idx % 2 == 1 else 'FFFFFF'
                    autor_clean = sanitize_institutional_human_authorship(v.get("autor", leader_name), frente_name, leader_name)
                    act_clean = sanitize_institutional_human_authorship(v.get("tipo_actuacion", "Documento Base"), frente_name, leader_name)
                    res_clean = sanitize_institutional_human_authorship(v.get("resumen_cambio", ""), frente_name, leader_name)
                    
                    row_data = [
                        str(v.get("version", "v1.0")),
                        str(v.get("fecha", ""))[:16].replace("T", " "),
                        autor_clean,
                        f"{v.get('cargo_dependencia', frente_name)}",
                        f"[{act_clean}] {res_clean}"
                    ]
                    for c_idx, val in enumerate(row_data):
                        c = row_cells[c_idx]
                        set_docx_cell_bg(c, bg_hex)
                        p = c.paragraphs[0]
                        p.paragraph_format.space_before = Pt(2)
                        p.paragraph_format.space_after = Pt(2)
                        r = p.add_run(val)
                        r.font.size = Pt(8)
                        r.font.color.rgb = RGBColor(30, 41, 59)
                sp_v = doc.add_paragraph()
                sp_v.paragraph_format.space_after = Pt(6)

            # 2. Mesas de Trabajo, Revisiones y Avales Colegiados
            h2_sec = doc.add_paragraph()
            h2_sec.paragraph_format.space_before = Pt(8)
            h2_sec.paragraph_format.space_after = Pt(4)
            r_h2 = h2_sec.add_run("2. Registro de Mesas de Trabajo, Revisiones y Avales Colegiados")
            r_h2.font.bold = True
            r_h2.font.size = Pt(11)
            r_h2.font.color.rgb = RGBColor(30, 58, 138)

            aportes = doc_item.get("aportes_equipo", [])
            if aportes:
                t_ap = doc.add_table(rows=1, cols=5)
                t_ap.style = 'Table Grid'
                t_ap.alignment = WD_TABLE_ALIGNMENT.CENTER
                hdrs_ap = ["Fecha", "Participante / Instancia", "Dependencia / Estamento", "Tipo de Sesión", "Acuerdos y Decisiones"]
                for idx_c, h_txt in enumerate(hdrs_ap):
                    c = t_ap.cell(0, idx_c)
                    set_docx_cell_bg(c, '1E3A8A')
                    p = c.paragraphs[0]
                    p.paragraph_format.space_before = Pt(3)
                    p.paragraph_format.space_after = Pt(3)
                    r = p.add_run(h_txt)
                    r.font.bold = True
                    r.font.size = Pt(8)
                    r.font.color.rgb = RGBColor(255, 255, 255)
                for a_idx, ap in enumerate(aportes):
                    row_cells = t_ap.add_row().cells
                    bg_hex = 'F8FAFC' if a_idx % 2 == 1 else 'FFFFFF'
                    ap_autor = sanitize_institutional_human_authorship(ap.get("autor", ""), frente_name, leader_name)
                    ap_com = sanitize_institutional_human_authorship(ap.get("comentario", ""), frente_name, leader_name)
                    row_data = [
                        str(ap.get("fecha", ""))[:16].replace("T", " "),
                        ap_autor,
                        str(ap.get("cargo_dependencia", "")),
                        f"{ap.get('tipo', 'Mesa')} ({ap.get('seccion_referencia', 'General')})",
                        ap_com
                    ]
                    for c_idx, val in enumerate(row_data):
                        c = row_cells[c_idx]
                        set_docx_cell_bg(c, bg_hex)
                        p = c.paragraphs[0]
                        p.paragraph_format.space_before = Pt(2)
                        p.paragraph_format.space_after = Pt(2)
                        r = p.add_run(val)
                        r.font.size = Pt(8)
                        r.font.color.rgb = RGBColor(30, 41, 59)
                sp_a = doc.add_paragraph()
                sp_a.paragraph_format.space_after = Pt(6)
            else:
                p_no_ap = doc.add_paragraph("Documento técnico base formulado sin observaciones pendientes. Listo para sesión de validación y aval.")
                p_no_ap.runs[0].font.size = Pt(8.5)
                p_no_ap.runs[0].font.italic = True
                p_no_ap.runs[0].font.color.rgb = RGBColor(100, 116, 139)

            # 3. Evaluación Técnica de Cumplimiento de Criterios MEN
            auditorias = doc_item.get("auditorias_ia", [])
            if auditorias:
                ult = auditorias[0]
                h3_sec = doc.add_paragraph()
                h3_sec.paragraph_format.space_before = Pt(8)
                h3_sec.paragraph_format.space_after = Pt(4)
                r_h3 = h3_sec.add_run("3. Evaluación Técnica de Cumplimiento de Criterios MEN (Ley 749 / Dec. 2038)")
                r_h3.font.bold = True
                r_h3.font.size = Pt(11)
                r_h3.font.color.rgb = RGBColor(30, 58, 138)

                p_aud = doc.add_paragraph()
                p_aud.paragraph_format.space_after = Pt(4)
                r_aud = p_aud.add_run(
                    f"Índice de Alineación Normativa: {ult.get('puntaje_cumplimiento', 0)}% ({ult.get('nivel_concepto', 'Favorable')}) "
                    f"| Requisito evaluado: {ult.get('requisito_titulo', '')} | Versión: {ult.get('version_evaluada', '')}"
                )
                r_aud.font.bold = True
                r_aud.font.size = Pt(9)
                r_aud.font.color.rgb = RGBColor(30, 41, 59)

                for f_item in ult.get("fortalezas", []):
                    clean_f = sanitize_institutional_human_authorship(f_item, frente_name, leader_name)
                    p_f = doc.add_paragraph(style='List Bullet')
                    p_f.paragraph_format.space_after = Pt(2)
                    rf = p_f.add_run(f"Criterio verificado: {clean_f}")
                    rf.font.size = Pt(8.5)
                    rf.font.color.rgb = RGBColor(71, 85, 105)

        io_stream = io.BytesIO()
        doc.save(io_stream)
        io_stream.seek(0)
        safe_title = "".join(c for c in clean_title if c.isalnum() or c in (' ', '_', '-')).rstrip()
        filename = f"{safe_title[:40].replace(' ', '_')}_{datetime.datetime.now().strftime('%Y%m%d')}.docx"
        return send_file(io_stream, as_attachment=True, download_name=filename, mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    except Exception as e:
        print(f"[CC] Word Download Error: {e}")
        return str(e), 500


@cambio_caracter_bp.route('/api/cambio_caracter/download_pdf', methods=['POST'])
def api_cc_download_pdf():
    try:
        inst_id = resolve_inst_id(request.form.get('inst_id'))
        doc_id = request.form.get('doc_id', '')
        title = request.form.get('title', 'Documento Institucional - Cambio de Caracter')
        text = request.form.get('content', '')
        include_trace = request.form.get('include_traceability', '1') == '1'

        project = get_cc_project(inst_id)
        meta_doc = next((h for h in project.get("ai_history", []) if h.get("id") == doc_id), None)
        doc_item = get_cc_doc(inst_id, doc_id, meta_doc=meta_doc) if meta_doc else None
        if not text and doc_item:
            text = doc_item.get("contenido", "")

        frente_name = doc_item.get("frente", "General") if doc_item else "General"
        leader_name = doc_item.get("autor", "") if doc_item else ""
        clean_title = sanitize_institutional_human_authorship(title, frente_name, leader_name)
        clean_text = sanitize_institutional_human_authorship(text, frente_name, leader_name)

        from fpdf import FPDF
        from fpdf.fonts import FontFace

        class CC_PDF(FPDF):
            def header(self):
                self.set_y(8)
                self.set_font("helvetica", "B", 9.5)
                self.set_text_color(30, 58, 138)  # Navy #1E3A8A
                self.cell(0, 5, "INSTITUCION UNIVERSITARIA SIMON RODRIGUEZ - UNINTENALCO - CAMBIO DE CARACTER A INSTITUCION UNIVERSITARIA", border=0, align="C")
                self.ln(5)
                self.set_font("helvetica", "I", 7.5)
                self.set_text_color(100, 116, 139)
                self.cell(0, 4, "Sistema de Aseguramiento de la Calidad (SIAC 360) - Expediente Tecnico Colegiado", border=0, align="C")
                self.ln(5)
                self.set_draw_color(203, 213, 225)
                self.line(15, self.get_y(), 195, self.get_y())
                self.ln(5)

            def footer(self):
                self.set_y(-12)
                self.set_draw_color(226, 232, 240)
                self.line(15, self.get_y(), 195, self.get_y())
                self.set_font("helvetica", "I", 7.5)
                self.set_text_color(148, 163, 184)
                self.cell(0, 8, f"Pagina {self.page_no()} - Documento Tecnico Institucional INTENALCO", border=0, align="C")

        pdf = CC_PDF()
        pdf.set_margins(15, 20, 15)
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()

        # Título del Documento
        pdf.set_font("helvetica", "B", 13.5)
        pdf.set_text_color(30, 58, 138)
        pdf.set_x(15)
        pdf.multi_cell(180, 6.5, txt=clean_latin_pdf(clean_title), align="C")
        pdf.ln(1.5)

        # Subtítulo
        pdf.set_font("helvetica", "I", 8)
        pdf.set_text_color(100, 116, 139)
        pdf.set_x(15)
        pdf.cell(180, 4.5, txt=clean_latin_pdf("Documento Tecnico Base para Co-Creacion y Tramite ante Consejo Directivo"), align="C")
        pdf.ln(6)

        # Ficha de Metadatos Documentales en Tabla Estilizada
        if doc_item:
            with pdf.table(col_widths=(45, 45, 45, 45), borders_layout="ALL", line_height=5) as t_meta:
                r0 = t_meta.row()
                r0.cell(clean_latin_pdf(f"Codigo: {doc_item.get('codigo_doc', 'DOC-CC')}"), style=FontFace(family='helvetica', emphasis='BOLD', color=(30, 41, 59), fill_color=(241, 245, 249)))
                r0.cell(clean_latin_pdf(f"Version: {doc_item.get('version_actual', 'v1.0')}"), style=FontFace(family='helvetica', emphasis='BOLD', color=(30, 41, 59), fill_color=(241, 245, 249)))
                r0.cell(clean_latin_pdf(f"Estado: {doc_item.get('estado_editorial', 'En Construccion')}"), style=FontFace(family='helvetica', emphasis='BOLD', color=(30, 41, 59), fill_color=(241, 245, 249)))
                r0.cell(clean_latin_pdf(f"Producto: {doc_item.get('producto', 'P5')}"), style=FontFace(family='helvetica', emphasis='BOLD', color=(30, 41, 59), fill_color=(241, 245, 249)))

                r1 = t_meta.row()
                r1.cell(clean_latin_pdf(f"Categoria: {doc_item.get('categoria', 'Politicas y Modelos')}"), style=FontFace(family='helvetica', color=(51, 65, 85), fill_color=(248, 250, 252)))
                r1.cell(clean_latin_pdf(f"Frente: {doc_item.get('frente', 'General')}"), style=FontFace(family='helvetica', color=(51, 65, 85), fill_color=(248, 250, 252)))
                r1.cell(clean_latin_pdf(f"Requisito: {(doc_item.get('requisito_id') or 'REQ-01').upper()}"), style=FontFace(family='helvetica', color=(51, 65, 85), fill_color=(248, 250, 252)))
                r1.cell(clean_latin_pdf(f"Fase: {doc_item.get('fase', 'Fase III')}"), style=FontFace(family='helvetica', color=(51, 65, 85), fill_color=(248, 250, 252)))
            pdf.ln(5)

        # Parsear bloques Markdown y renderizar
        blocks = parse_markdown_blocks(clean_text)
        for blk in blocks:
            b_type = blk.get('type')
            if b_type == 'h1':
                pdf.ln(3)
                pdf.set_font("helvetica", "B", 12)
                pdf.set_text_color(30, 58, 138)
                pdf.set_x(15)
                pdf.multi_cell(180, 6, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
                pdf.ln(1)
            elif b_type == 'h2':
                pdf.ln(2.5)
                pdf.set_font("helvetica", "B", 10.5)
                pdf.set_text_color(49, 46, 129)
                pdf.set_x(15)
                pdf.multi_cell(180, 5.5, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
                pdf.ln(1)
            elif b_type == 'h3':
                pdf.ln(2)
                pdf.set_font("helvetica", "B", 9.5)
                pdf.set_text_color(30, 41, 59)
                pdf.set_x(15)
                pdf.multi_cell(180, 5, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
                pdf.ln(1)
            elif b_type == 'h4':
                pdf.ln(1.5)
                pdf.set_font("helvetica", "B", 8.5)
                pdf.set_text_color(71, 85, 105)
                pdf.set_x(15)
                pdf.multi_cell(180, 4.5, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
            elif b_type == 'bullet':
                pdf.set_font("helvetica", size=8.5)
                pdf.set_text_color(51, 65, 85)
                pdf.set_x(18)
                pdf.multi_cell(174, 4.2, txt=clean_latin_pdf("* " + blk.get('text', '').replace('**', '')))
                pdf.ln(0.8)
            elif b_type == 'numbered':
                pdf.set_font("helvetica", size=8.5)
                pdf.set_text_color(51, 65, 85)
                pdf.set_x(18)
                pdf.multi_cell(174, 4.2, txt=clean_latin_pdf(f"{blk.get('num', '')}. {blk.get('text', '').replace('**', '')}"))
                pdf.ln(0.8)
            elif b_type == 'quote':
                pdf.set_font("helvetica", "I", 8)
                pdf.set_text_color(71, 85, 105)
                pdf.set_x(22)
                pdf.multi_cell(166, 4.2, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
                pdf.ln(1)
            elif b_type == 'hr':
                pdf.ln(1.5)
                pdf.set_draw_color(226, 232, 240)
                pdf.line(15, pdf.get_y(), 195, pdf.get_y())
                pdf.ln(1.5)
            elif b_type == 'table':
                headers = blk.get('headers', [])
                rows = blk.get('rows', [])
                if headers:
                    n_cols = len(headers)
                    w_each = 180.0 / n_cols
                    col_widths = [w_each] * n_cols
                    f_size = 7.5 if n_cols > 5 else 8
                    pdf.ln(2)
                    pdf.set_font("helvetica", size=f_size)
                    with pdf.table(col_widths=col_widths, borders_layout="ALL", line_height=4.8) as t_data:
                        r_hdr = t_data.row()
                        for h in headers:
                            r_hdr.cell(clean_latin_pdf(h.replace('**', '')), style=FontFace(family='helvetica', emphasis='BOLD', color=(255, 255, 255), fill_color=(30, 58, 138)))
                        for r_idx, r_data in enumerate(rows):
                            row_item = t_data.row()
                            fill_c = (248, 250, 252) if r_idx % 2 == 1 else (255, 255, 255)
                            for c_idx in range(n_cols):
                                cell_val = r_data[c_idx] if c_idx < len(r_data) else ""
                                row_item.cell(clean_latin_pdf(cell_val.replace('**', '')), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                    pdf.ln(2.5)
            else:
                pdf.set_font("helvetica", size=8.5)
                pdf.set_text_color(51, 65, 85)
                pdf.set_x(15)
                pdf.multi_cell(180, 4.5, txt=clean_latin_pdf(blk.get('text', '').replace('**', '')))
                pdf.ln(1.2)

        # ANEXO DE TRAZABILIDAD Y CO-CONSTRUCCIÓN INSTITUCIONAL
        if include_trace and doc_item:
            pdf.add_page()
            pdf.set_x(15)

            pdf.set_font("helvetica", "B", 12.5)
            pdf.set_text_color(30, 58, 138)
            pdf.multi_cell(180, 6, txt="ANEXO DE TRAZABILIDAD Y CO-CONSTRUCCION INSTITUCIONAL")
            pdf.ln(1)

            pdf.set_font("helvetica", "I", 8.5)
            pdf.set_text_color(71, 85, 105)
            pdf.set_x(15)
            pdf.multi_cell(180, 4.5, txt="Evidencia Documental de Autoria y Trabajo Colegiado para Pares Academicos del MEN")
            pdf.ln(2)

            pdf.set_font("helvetica", size=8)
            pdf.set_text_color(71, 85, 105)
            pdf.set_x(15)
            intro_pdf = (
                "El presente anexo certifica la formulacion colegiada, el liderazgo tecnico institucional, el control "
                "de versiones por dependencia y las sesiones de co-creacion adelantadas por el equipo de INTENALCO "
                "EDUCACION SUPERIOR en el marco de la redefinicion a Institucion Universitaria (Ley 749 de 2002 y Decreto 2038 de 2023)."
            )
            pdf.multi_cell(180, 4.2, txt=clean_latin_pdf(intro_pdf))
            pdf.ln(4)

            # 1. Historial de Versiones
            pdf.set_font("helvetica", "B", 10)
            pdf.set_text_color(30, 58, 138)
            pdf.set_x(15)
            pdf.multi_cell(180, 5, txt="1. Historial de Versiones y Co-Edicion del Equipo Tecnico")
            pdf.ln(1.5)

            versiones = doc_item.get("bitacora_versiones", [])
            if versiones:
                pdf.set_font("helvetica", size=7.5)
                with pdf.table(col_widths=(18, 24, 40, 38, 60), borders_layout="ALL", line_height=4.5) as t_ver:
                    r_hdr = t_ver.row()
                    for h_t in ["Version", "Fecha", "Responsable", "Dependencia", "Actuacion y Resumen"]:
                        r_hdr.cell(clean_latin_pdf(h_t), style=FontFace(family='helvetica', emphasis='BOLD', color=(255, 255, 255), fill_color=(30, 58, 138)))
                    for v_idx, v in enumerate(versiones):
                        r_item = t_ver.row()
                        fill_c = (248, 250, 252) if v_idx % 2 == 1 else (255, 255, 255)
                        autor_c = sanitize_institutional_human_authorship(v.get("autor", leader_name), frente_name, leader_name)
                        act_c = sanitize_institutional_human_authorship(v.get("tipo_actuacion", "Documento Base"), frente_name, leader_name)
                        res_c = sanitize_institutional_human_authorship(v.get("resumen_cambio", ""), frente_name, leader_name)
                        r_item.cell(clean_latin_pdf(str(v.get("version", "v1.0"))), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(str(v.get("fecha", ""))[:16].replace("T", " ")), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(autor_c), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(f"{v.get('cargo_dependencia', frente_name)}"), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(f"[{act_c}] {res_c}"), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                pdf.ln(4)

            # 2. Mesas de Trabajo, Revisiones y Avales Colegiados
            pdf.set_font("helvetica", "B", 10)
            pdf.set_text_color(30, 58, 138)
            pdf.set_x(15)
            pdf.multi_cell(180, 5, txt="2. Registro de Mesas de Trabajo, Revisiones y Avales Colegiados")
            pdf.ln(1.5)

            aportes = doc_item.get("aportes_equipo", [])
            if aportes:
                pdf.set_font("helvetica", size=7.5)
                with pdf.table(col_widths=(22, 40, 38, 30, 50), borders_layout="ALL", line_height=4.5) as t_ap:
                    r_hdr = t_ap.row()
                    for h_t in ["Fecha", "Participante", "Dependencia", "Tipo Sesion", "Acuerdos y Decisiones"]:
                        r_hdr.cell(clean_latin_pdf(h_t), style=FontFace(family='helvetica', emphasis='BOLD', color=(255, 255, 255), fill_color=(30, 58, 138)))
                    for a_idx, ap in enumerate(aportes):
                        r_item = t_ap.row()
                        fill_c = (248, 250, 252) if a_idx % 2 == 1 else (255, 255, 255)
                        ap_autor = sanitize_institutional_human_authorship(ap.get("autor", ""), frente_name, leader_name)
                        ap_com = sanitize_institutional_human_authorship(ap.get("comentario", ""), frente_name, leader_name)
                        r_item.cell(clean_latin_pdf(str(ap.get("fecha", ""))[:16].replace("T", " ")), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(ap_autor), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(str(ap.get("cargo_dependencia", ""))), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(f"{ap.get('tipo', 'Mesa')} ({ap.get('seccion_referencia', 'General')})"), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                        r_item.cell(clean_latin_pdf(ap_com), style=FontFace(family='helvetica', color=(30, 41, 59), fill_color=fill_c))
                pdf.ln(4)
            else:
                pdf.set_font("helvetica", "I", 8)
                pdf.set_text_color(100, 116, 139)
                pdf.set_x(15)
                pdf.multi_cell(180, 4.5, txt=clean_latin_pdf("Documento tecnico base formulado sin observaciones pendientes. Listo para sesion de validacion y aval."))
                pdf.ln(3)

            # 3. Evaluación Técnica de Cumplimiento de Criterios MEN
            auditorias = doc_item.get("auditorias_ia", [])
            if auditorias:
                ult = auditorias[0]
                pdf.set_font("helvetica", "B", 10)
                pdf.set_text_color(30, 58, 138)
                pdf.set_x(15)
                pdf.multi_cell(180, 5, txt="3. Evaluacion Tecnica de Cumplimiento de Criterios MEN (Ley 749 / Dec. 2038)")
                pdf.ln(1)

                pdf.set_font("helvetica", "B", 8.5)
                pdf.set_text_color(30, 41, 59)
                pdf.set_x(15)
                aud_hdr = f"Indice de Alineacion Normativa: {ult.get('puntaje_cumplimiento', 0)}% ({ult.get('nivel_concepto', 'Favorable')}) | Evaluacion: {ult.get('requisito_titulo', '')}"
                pdf.multi_cell(180, 4.5, txt=clean_latin_pdf(aud_hdr))
                pdf.ln(1)

                pdf.set_font("helvetica", size=8)
                pdf.set_text_color(71, 85, 105)
                for f_it in ult.get("fortalezas", []):
                    clean_f = sanitize_institutional_human_authorship(f_it, frente_name, leader_name)
                    pdf.set_x(18)
                    pdf.multi_cell(174, 4, txt=clean_latin_pdf(f"* Criterio verificado: {clean_f}"))
                    pdf.ln(0.5)

        pdf_bytes = pdf.output()
        if isinstance(pdf_bytes, str):
            pdf_bytes = pdf_bytes.encode('latin-1')

        io_stream = io.BytesIO(pdf_bytes)
        safe_name = "".join(c for c in clean_title if c.isalnum() or c in (' ', '_', '-')).rstrip()
        filename = f"{safe_name[:40].replace(' ', '_')}_{datetime.datetime.now().strftime('%Y%m%d')}.pdf"
        return send_file(io_stream, as_attachment=True, download_name=filename, mimetype="application/pdf")
    except Exception as e:
        print(f"[CC] PDF Download Error: {e}")
        return str(e), 500

@cambio_caracter_bp.route('/api/cambio_caracter/export_excel', methods=['GET'])
def api_cc_export_excel():
    try:
        inst_id = resolve_inst_id(request.args.get('inst_id'))
        project = get_cc_project(inst_id)

        wb = openpyxl.Workbook()
        
        # Styles
        header_fill = PatternFill(start_color="312E81", end_color="312E81", fill_type="solid") # Dark Indigo
        sub_fill = PatternFill(start_color="4338CA", end_color="4338CA", fill_type="solid")
        zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
        font_header = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        font_data = Font(name="Calibri", size=10)
        font_bold = Font(name="Calibri", size=10, bold=True)
        thin_border = Border(
            left=Side(style='thin', color='CBD5E1'),
            right=Side(style='thin', color='CBD5E1'),
            top=Side(style='thin', color='CBD5E1'),
            bottom=Side(style='thin', color='CBD5E1')
        )

        def style_header_row(ws, cols):
            for col_num in range(1, cols + 1):
                cell = ws.cell(row=1, column=col_num)
                cell.fill = header_fill
                cell.font = font_header
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.row_dimensions[1].height = 28

        def autofit_cols(ws):
            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    val_str = str(cell.value or '')
                    if '\n' in val_str:
                        val_str = max(val_str.split('\n'), key=len)
                    max_len = max(max_len, len(val_str))
                ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 48)

        # 1. SHEET: FASES Y PLAN
        ws_fases = wb.active
        ws_fases.title = "Fases del Plan"
        headers_fases = ["Fase", "Nombre", "Periodo", "Propósito", "Productos e Hitos", "Progreso (%)", "Estado"]
        ws_fases.append(headers_fases)
        style_header_row(ws_fases, len(headers_fases))
        for row_idx, f in enumerate(project.get("fases", []), start=2):
            ws_fases.append([
                f.get("numero", ""),
                f.get("nombre", ""),
                f.get("periodo", ""),
                f.get("proposito", ""),
                f.get("productos_hitos", ""),
                f.get("progreso", 0),
                f.get("estado", "")
            ])
            for c in range(1, len(headers_fases) + 1):
                cell = ws_fases.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_fases)

        # 2. SHEET: CRONOGRAMA QUINCENAL
        ws_q = wb.create_sheet(title="Cronograma Quincenal")
        headers_q = ["Quincena", "Hito Verificable", "Producto Asociado", "Responsable Líder", "Estado", "Notas"]
        ws_q.append(headers_q)
        style_header_row(ws_q, len(headers_q))
        for row_idx, q in enumerate(project.get("quincenas", []), start=2):
            ws_q.append([
                q.get("quincena", ""),
                q.get("hito", ""),
                q.get("producto_asociado", ""),
                q.get("responsable", ""),
                q.get("estado", ""),
                q.get("notas", "")
            ])
            for c in range(1, len(headers_q) + 1):
                cell = ws_q.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_q)

        # 3. SHEET: FRENTES Y LÍDERES
        ws_fr = wb.create_sheet(title="Frentes y Líderes")
        headers_fr = ["Frente de Trabajo", "Líder Responsable", "Qué se Diagnosticará", "Qué se Hará (Hallazgos)", "Asesoría Experta", "Periodo", "Progreso (%)", "Estado"]
        ws_fr.append(headers_fr)
        style_header_row(ws_fr, len(headers_fr))
        for row_idx, fr in enumerate(project.get("frentes", []), start=2):
            ws_fr.append([
                fr.get("nombre", ""),
                fr.get("lider", ""),
                fr.get("que_diagnosticara", ""),
                fr.get("que_se_hara", ""),
                fr.get("asesoria", ""),
                fr.get("periodo", ""),
                fr.get("progreso", 0),
                fr.get("estado", "")
            ])
            for c in range(1, len(headers_fr) + 1):
                cell = ws_fr.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_fr)

        # 4. SHEET: MATRIZ DE BRECHAS
        ws_br = wb.create_sheet(title="Matriz de Brechas")
        headers_br = ["Código", "Frente", "Fuente Normativa", "Descripción Brecha", "Evidencia Disponible", "Evidencia Faltante", "Tratamiento / Acción", "Responsable", "Plazo", "Prioridad", "Estado"]
        ws_br.append(headers_br)
        style_header_row(ws_br, len(headers_br))
        for row_idx, br in enumerate(project.get("brechas", []), start=2):
            ws_br.append([
                br.get("id", ""),
                br.get("frente", ""),
                br.get("fuente_normativa", ""),
                br.get("descripcion", ""),
                br.get("evidencia_disponible", ""),
                br.get("evidencia_faltante", ""),
                br.get("accion_propuesta", ""),
                br.get("responsable", ""),
                br.get("plazo", ""),
                br.get("prioridad", ""),
                br.get("estado", "")
            ])
            for c in range(1, len(headers_br) + 1):
                cell = ws_br.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_br)

        # 5. SHEET: PRODUCTOS P1-P10
        ws_pr = wb.create_sheet(title="Productos Entregables")
        headers_pr = ["Código", "Producto", "Contenido Mínimo", "Fase Entrega", "Líder Responsable", "Versión", "Fecha Límite", "Estado"]
        ws_pr.append(headers_pr)
        style_header_row(ws_pr, len(headers_pr))
        for row_idx, pr in enumerate(project.get("productos", []), start=2):
            ws_pr.append([
                pr.get("codigo", ""),
                pr.get("nombre", ""),
                pr.get("contenido_minimo", ""),
                pr.get("fase", ""),
                pr.get("responsable", ""),
                pr.get("version", ""),
                pr.get("fecha_limite", ""),
                pr.get("estado", "")
            ])
            for c in range(1, len(headers_pr) + 1):
                cell = ws_pr.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_pr)

        # 6. SHEET: RIESGOS Y CONTROLES
        ws_rk = wb.create_sheet(title="Matriz de Riesgos")
        headers_rk = ["Código", "Categoría", "Riesgo Identificado", "Probabilidad", "Impacto", "Control Preventivo / Mitigación", "Responsable", "Estado"]
        ws_rk.append(headers_rk)
        style_header_row(ws_rk, len(headers_rk))
        for row_idx, rk in enumerate(project.get("riesgos", []), start=2):
            ws_rk.append([
                rk.get("id", ""),
                rk.get("categoria", ""),
                rk.get("descripcion", ""),
                rk.get("probabilidad", ""),
                rk.get("impacto", ""),
                rk.get("control", ""),
                rk.get("responsable", ""),
                rk.get("estado", "")
            ])
            for c in range(1, len(headers_rk) + 1):
                cell = ws_rk.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_rk)

        # 7. SHEET: REQUISITOS NORMATIVOS
        ws_rq = wb.create_sheet(title="Requisitos Normativos")
        headers_rq = ["ID", "Eje", "Factor", "Título", "Aspecto Exigido", "Evidencia Exigida", "Norma / Ley", "Estado", "Observaciones", "Evidencias Cargadas"]
        ws_rq.append(headers_rq)
        style_header_row(ws_rq, len(headers_rq))
        req_states = project.get("requisitos", {})
        for row_idx, req in enumerate(REQUISITOS, start=2):
            r_data = req_states.get(req["id"], {})
            ev_count = len(r_data.get("evidences", []))
            ws_rq.append([
                req.get("id", ""),
                req.get("eje", ""),
                req.get("factor", ""),
                req.get("title", ""),
                req.get("desc", ""),
                req.get("evidencia_requerida", ""),
                req.get("ley", ""),
                r_data.get("status", "Pendiente"),
                r_data.get("notes", ""),
                ev_count
            ])
            for c in range(1, len(headers_rq) + 1):
                cell = ws_rq.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_rq)

        # 8. SHEET: DOCUMENTOS Y TRAZABILIDAD DE EQUIPO
        ws_dc = wb.create_sheet(title="Documentos y Trabajo Equipo")
        headers_dc = [
            "Código Doc", "Título del Documento", "Categoría", "Producto", "Frente",
            "Requisito MEN", "Versión Actual", "Estado Editorial", "Último Autor / Dependencia",
            "N° Versiones", "N° Aportes / Mesas", "Cumplimiento Normativo IA (%)"
        ]
        ws_dc.append(headers_dc)
        style_header_row(ws_dc, len(headers_dc))
        for row_idx, d_item in enumerate(project.get("ai_history", []), start=2):
            auds = d_item.get("auditorias_ia") or []
            latest_aud = auds[0] if auds else d_item.get("latest_audit_summary")
            pct_ia = f"{latest_aud.get('puntaje_cumplimiento', 0)}%" if isinstance(latest_aud, dict) else "Pendiente auditar"
            v_cnt = len(d_item["bitacora_versiones"]) if isinstance(d_item.get("bitacora_versiones"), list) else int(d_item.get("versiones_count") or 1)
            ap_cnt = len(d_item["aportes_equipo"]) if isinstance(d_item.get("aportes_equipo"), list) else int(d_item.get("aportes_count") or 0)
            ws_dc.append([
                d_item.get("codigo_doc", ""),
                d_item.get("titulo", ""),
                d_item.get("categoria", ""),
                d_item.get("producto", ""),
                d_item.get("frente", ""),
                d_item.get("requisito_id", ""),
                d_item.get("version_actual", "v1.0"),
                d_item.get("estado_editorial", "En Construcción"),
                f"{d_item.get('autor', '')} ({d_item.get('cargo_dependencia', '')})",
                v_cnt,
                ap_cnt,
                pct_ia
            ])
            for c in range(1, len(headers_dc) + 1):
                cell = ws_dc.cell(row=row_idx, column=c)
                cell.font = font_data
                cell.border = thin_border
                if row_idx % 2 == 0: cell.fill = zebra_fill
        autofit_cols(ws_dc)

        output_stream = io.BytesIO()
        wb.save(output_stream)
        output_stream.seek(0)
        filename = f"Matriz_Planeacion_Cambio_Caracter_{datetime.datetime.now().strftime('%Y%m%d')}.xlsx"
        return send_file(output_stream, as_attachment=True, download_name=filename, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        print(f"[CC] Excel Export Error: {e}")
        return str(e), 500


@cambio_caracter_bp.route('/api/cambio_caracter/reset_project', methods=['POST'])
def api_cc_reset_project():
    """Elimina todos los registros de prueba, evidencias y versiones previas del proyecto de Cambio de Carácter y lo reinicia en 0%."""
    try:
        data = request.json or {}
        inst_id = resolve_inst_id(data.get("inst_id"))
        existing = get_cc_project(inst_id, strict=False)

        paths_to_delete = []
        for r_val in (existing.get("requisitos") or {}).values():
            for ev in (r_val.get("evidences") or []):
                if ev.get("path"):
                    paths_to_delete.append(ev["path"])

        for doc_meta in (existing.get("ai_history") or []):
            doc_id = doc_meta.get("id")
            doc_full = get_cc_doc(inst_id, doc_id, meta_doc=doc_meta) if doc_id else doc_meta
            if doc_full.get("storage_path"):
                paths_to_delete.append(doc_full["storage_path"])
            if doc_full.get("supabase_storage_path"):
                paths_to_delete.append(doc_full["supabase_storage_path"])
            for v in (doc_full.get("bitacora_versiones") or []):
                if v.get("storage_path"):
                    paths_to_delete.append(v["storage_path"])
            if doc_id:
                delete_cc_doc(inst_id, doc_id)

        _delete_statistics_row(_cc_archive_table_id(inst_id))

        unique_paths = list({p for p in paths_to_delete if p})
        try:
            col_items = supabase.storage.from_('evidencias').list(f"inst_{inst_id}/cambio_caracter/documentos_colectivos") or []
            for x in col_items:
                if x.get("name"):
                    unique_paths.append(f"inst_{inst_id}/cambio_caracter/documentos_colectivos/{x['name']}")
        except Exception:
            pass
        unique_paths = list(set(unique_paths))
        if unique_paths:
            try:
                supabase.storage.from_('evidencias').remove(unique_paths)
            except Exception as st_err:
                print(f"[CC] Storage cleanup warning: {st_err}")

        clean_project = build_clean_cc_project(inst_id)
        save_cc_project(inst_id, clean_project)
        return jsonify({
            "status": "success",
            "message": "El módulo de Cambio de Carácter ha sido reiniciado completamente en limpio (0%).",
            "deleted_files_count": len(unique_paths),
            "data": clean_project
        })
    except Exception as e:
        print(f"[CC] Reset Project Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


def generate_manual_operativo_docx_bytes():
    """Genera el Manual Operativo y Metodológico Paso a Paso del Módulo de Cambio de Carácter Académico (SKEL360)."""
    doc = docx.Document()
    for section in doc.sections:
        section.top_margin = Inches(0.85)
        section.bottom_margin = Inches(0.85)
        section.left_margin = Inches(0.95)
        section.right_margin = Inches(0.95)

    h0 = doc.add_heading("MANUAL OPERATIVO Y METODOLÓGICO PASO A PASO", level=0)
    h0.alignment = WD_ALIGN_PARAGRAPH.CENTER

    sub = doc.add_paragraph()
    sub.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r_sub = sub.add_run(
        "Módulo de Cambio de Carácter Académico (Ley 749 de 2002 · Decreto 1330 de 2019 · Decreto 2038 de 2023)\n"
        "Guía de Utilización de Botones, Flujo Cronológico de Trabajo en Equipo y Trazabilidad Probatoria en Supabase (skel360.online)"
    )
    r_sub.font.bold = True
    r_sub.font.size = Pt(10.5)
    r_sub.font.color.rgb = RGBColor(79, 70, 229)

    doc.add_paragraph()

    # SECCIÓN 1: ARQUITECTURA DE ALMACENAMIENTO Y TRAZABILIDAD
    doc.add_heading("1. ¿Cómo funciona la Trazabilidad y dónde reposan los documentos?", level=1)
    p1 = doc.add_paragraph(
        "Todo el trabajo realizado por el equipo institucional en https://skel360.online/cambio_caracter queda respaldado en tiempo real en dos capas de Supabase:"
    )
    doc.add_paragraph("Base de Datos (Tabla 'statistics' -> Clave CC_PROJ_7): Guarda el estado de las 6 Fases, 12 Quincenas, 13 Frentes, 56 Requisitos (con las 6 preguntas de verificación), Matriz de Brechas, Productos P1-P10, bitácora de versiones, aportes de mesas de trabajo y dictámenes de auditoría IA.", style='List Bullet')
    doc.add_paragraph("Repositorio Cloud de Archivos (Supabase Storage -> Bucket 'evidencias'): Guarda todos los archivos probatorios (.pdf, .docx, .xlsx) subidos en los 56 requisitos y genera automáticamente un archivo Word (.docx) en la nube por cada versión de los documentos trabajados en equipo, indexándolo automáticamente al requisito normativo correspondiente.", style='List Bullet')

    # SECCIÓN 2: BOTONES DE LA BARRA SUPERIOR (HERO BANNER)
    doc.add_heading("2. Función de cada Botón de la Barra Superior Principal", level=1)
    t_hero = doc.add_table(rows=1, cols=3)
    t_hero.style = 'Table Grid'
    hdr_h = ["Botón en Pantalla", "¿Para qué sirve?", "¿Cuándo utilizarlo?"]
    for i, h_txt in enumerate(hdr_h):
        c = t_hero.cell(0, i)
        c.text = h_txt
        for r in c.paragraphs[0].runs:
            r.font.bold = True
            r.font.size = Pt(9)

    hero_rows = [
        ("Guía / Manual Paso a Paso", "Abre en pantalla la guía metodológica interactiva y permite descargar este Manual Operativo en Word (.docx).", "En cualquier momento para orientar a los líderes de frente o al equipo de calidad."),
        ("Subir / Crear Documento en Equipo", "Abre la ventana para importar un documento que usted ya tenga en Word/PDF (ej. Modelo Pedagógico, Estatuto General, PEI) o crear uno nuevo en la Mesa de Co-Construcción.", "Cada vez que vaya a poner un documento institucional a disposición del equipo para lectura, co-edición y auditoría IA."),
        ("Asistente IA Experto MEN", "Genera borradores técnicos, diagnósticos o capítulos desde cero con apoyo de Inteligencia Artificial especializada en Ley 749 y Decreto 2038.", "Cuando necesite estructurar un capítulo nuevo o analizar brechas de un frente completo."),
        ("Exportar Master (Excel)", "Descarga el libro Excel maestro con 8 hojas (Cronograma, Frentes, Brechas, Productos, Riesgos, 56 Requisitos y Trazabilidad de Documentos).", "Al cierre de cada quincena o para presentar el tablero consolidado al Comité Directivo y Pares."),
        ("Guardar Todo", "Sincroniza manualmente cualquier cambio realizado en las tablas con la base de datos de Supabase.", "Después de actualizar porcentajes o estados generales (aunque los modales guardan automáticamente)."),
        ("Reiniciar en Limpio (0%)", "Elimina datos previos o de prueba y deja todo el módulo en 0% de avance para iniciar un proceso desde cero.", "Únicamente al iniciar formalmente el proceso con los documentos definitivos de la institución.")
    ]
    for b_name, b_purpose, b_when in hero_rows:
        rc = t_hero.add_row().cells
        rc[0].text = b_name
        rc[1].text = b_purpose
        rc[2].text = b_when
        for cell in rc:
            for r in cell.paragraphs[0].runs:
                r.font.size = Pt(8.5)

    doc.add_paragraph()

    # SECCIÓN 3: RUTA CRONOLÓGICA PASO A PASO (LOS 7 PASOS MAESTROS)
    doc.add_heading("3. Ruta Metodológica Paso a Paso (Orden Recomendado de Trabajo)", level=1)

    steps = [
        (
            "PASO 1: Configurar Responsables en la Pestaña 2 (Frentes y Líderes) y Pestaña 1 (Cronograma)",
            [
                "Ingrese a la Pestaña '2. Frentes y Líderes (13)'.",
                "En cada uno de los 13 frentes sectoriales (Gobierno, PEI, Oferta y Currículo, Investigación, Bienestar, Financiero, etc.), haga clic en el botón 'Editar (Lápiz)'.",
                "Asigne el nombre y correo del Líder Responsable (conectado a los usuarios de SKEL360) y deje el estado inicial en 'En Ejecución' o 'Pendiente'.",
                "Luego pase a la Pestaña '1. Fases y Cronograma (12 Q)' y active la Fase I ('En Ejecución') y la Quincena 1 (Q1) usando el botón de edición de cada fila."
            ]
        ),
        (
            "PASO 2: Evaluar la Línea Base en la Pestaña 3 (Requisitos Normativos - 6 Preguntas)",
            [
                "Ingrese a la Pestaña '3. Requisitos (6 Preguntas)' donde están los 56 requisitos de la Ley 749 de 2002 y Decreto 2038 de 2023 organizados por Ejes.",
                "En cada requisito, marque los 6 botones de verificación diagnóstica: [1. ¿Existe?] [2. ¿Vigente?] [3. ¿Aprobado?] [4. ¿Pertinente?] [5. ¿Se aplica?] [6. ¿Evidencia?].",
                "Haga clic en el botón 'Gestionar Evidencias / Margy IA' de cada requisito para abrir su expediente:",
                "  - En la sub-pestaña 'Repositorio de Evidencias por Fase': Seleccione la Fase (ej. Fase I o II), el Tipo de Soporte (Acto Administrativo, Documento Maestro, Acta de Socialización), la versión (v1.0) y suba el archivo PDF/Word a Supabase con el botón 'Cargar al Histórico'.",
                "  - En la sub-pestaña 'Asesoría Experta Margy IA': Use los botones rápidos ('¿Qué evidencia exacta exige el MEN aquí?', '¿Cómo demostrar que se aplica con resultados?') si tiene dudas sobre cómo cumplir ese requisito."
            ]
        ),
        (
            "PASO 3: Subir sus Documentos Maestros (ej. Modelo Pedagógico, Reglamentos) para Trabajo en Equipo",
            [
                "Diríjase a la Pestaña '5. Productos Entregables (P1-P10)' o a la Pestaña '7. Mesa Co-Construcción, IA & Trazabilidad'.",
                "Observe que un mismo Producto (por ejemplo P5: Propuesta Académica y Curricular, o P4: Reforma Estatutaria y Reglamentaria) agrupa varios documentos independientes.",
                "Haga clic en el botón '+ Subir / Crear Documento del Equipo'.",
                "En la ventana que se abre:",
                "  1. Escriba el Título del documento (ej. 'Modelo Pedagógico Institucional', 'Reglamento Estudiantil', 'Política de Investigación').",
                "  2. Seleccione la Categoría ('Políticas y Modelos', 'Reglamentos y Estatutos', etc.).",
                "  3. Asócielo al Producto Entregable (P1 a P10), al Frente Sectorial y al Requisito Normativo MEN exacto (ej. req_17 Modelo Pedagógico).",
                "  4. Indique la Fase actual, la Versión inicial (v1.0) y el Autor/Dependencia que lo carga.",
                "  5. En el recuadro azul, seleccione su archivo Word (.docx) o PDF desde su computador y haga clic en 'Crear y Publicar para el Equipo'.",
                "El sistema extraerá todo el texto para edición colaborativa, guardará el archivo Word v1.0 en Supabase Storage y lo vinculará automáticamente como evidencia del requisito seleccionado."
            ]
        ),
        (
            "PASO 4: Co-Edición, Mesas de Trabajo y Trazabilidad de Equipo (Pestaña 7)",
            [
                "En la Pestaña '7. Mesa Co-Construcción, IA & Trazabilidad', seleccione el documento en la columna izquierda.",
                "En el panel central (Editor Colaborativo), cualquier líder o miembro del equipo puede enriquecer o ajustar el contenido.",
                "Antes de guardar una modificación, diligencie la barra 'Registrar Nueva Versión en Bitácora': indique su Nombre/Dependencia, la Fase, el Tipo de Actuación ('Aporte Mesa de Trabajo', 'Revisión Par Interno', 'Ajuste por Auditoría IA', 'Aval Consejo Académico') y el resumen de qué se modificó.",
                "Haga clic en el botón verde 'Guardar Nueva Versión':",
                "  - El sistema incrementa automáticamente la versión (v1.0 -> v1.1 -> v1.2).",
                "  - Guarda la foto exacta (snapshot) de esa versión en la pestaña 'Bitácora de Versiones' (con el botón 'Ver texto de esta versión').",
                "  - Genera y sube automáticamente el nuevo archivo .docx con Anexo de Trazabilidad a Supabase Storage y actualiza la evidencia en el Requisito MEN.",
                "Además, en la sub-pestaña 'Aportes y Avales del Equipo' del panel derecho, haga clic en '+ Registrar Aporte / Acta / Aval' para dejar constancia de los acuerdos de mesas de trabajo con docentes, directivos, estudiantes o egresados."
            ]
        ),
        (
            "PASO 5: Auditar el Documento con IA contra la Norma MEN (Pestaña 7 - Panel Derecho)",
            [
                "Con el documento abierto en la Pestaña 7, vaya al panel derecho, sub-pestaña 'Auditoría IA MEN', y haga clic en el botón 'Ejecutar Auditoría IA'.",
                "La IA contrastará el contenido real de su documento contra el Requisito legal de la Ley 749 de 2002 / Decreto 1330 / Decreto 2038.",
                "Le entregará:",
                "  - El Porcentaje de Cumplimiento Normativo (0% a 100%) y el Nivel de Concepto.",
                "  - La evaluación de las 6 Preguntas Institucionales.",
                "  - Las Fortalezas detectadas para defender ante los Pares.",
                "  - Los Vacíos o Aspectos Faltantes.",
                "  - Un bloque de 'Texto Sugerido para Completar el Requisito' con el botón '+ Insertar Texto Sugerido en el Editor'. Al pulsarlo, el texto se incorpora al documento para que el equipo lo revise y guarde una nueva versión auditada."
            ]
        ),
        (
            "PASO 6: Gestionar Brechas y Riesgos (Pestañas 4 y 6)",
            [
                "En la Pestaña '4. Matriz de Brechas':",
                "  - Puede hacer clic en '+ Nueva Brecha' para registrar manualmente hallazgos derivados de la autoevaluación de los 56 requisitos.",
                "  - O hacer clic en 'Generar Brechas con IA' para que el sistema proponga brechas y su plan de tratamiento a partir del diagnóstico.",
                "  - Conforme el equipo cierre los documentos y evidencias, edite la brecha y cambie su estado a 'Cerrada'.",
                "En la Pestaña '6. Riesgos y Controles (12)': Revise periódicamente los 12 riesgos críticos del proceso y actualice sus controles preventivos."
            ]
        ),
        (
            "PASO 7: Descargar Soportes con Anexo Probatorio para Pares Académicos",
            [
                "En la Pestaña 7, cada documento cuenta con los botones 'Word + Anexo Trazabilidad' y 'PDF Oficial':",
                "  - Al descargarlos, el documento incluye el contenido técnico completo MÁS el 'ANEXO DE TRAZABILIDAD Y CONSTRUCCIÓN COLECTIVA', que contiene: (1) Tabla de Historial de Versiones y Co-Autores, (2) Tabla de Mesas de Trabajo y Avales Colegiados, y (3) Dictamen Interno de Cumplimiento Normativo IA.",
                "En la Pestaña 5 ('Productos Entregables P1-P10'), una vez todos los sub-documentos de un producto (ej. P5) estén aprobados, puede usar el botón 'Consolidar en Dossier' para integrar la síntesis ejecutiva del producto.",
                "Finalmente, descargue el 'Exportar Master (Excel)' en la barra superior como índice maestro de todo el Dossier."
            ]
        )
    ]

    for title_step, bullets in steps:
        doc.add_heading(title_step, level=2)
        for b in bullets:
            doc.add_paragraph(b, style='List Bullet')

    io_stream = io.BytesIO()
    doc.save(io_stream)
    io_stream.seek(0)
    return io_stream.getvalue()


@cambio_caracter_bp.route('/api/cambio_caracter/download_manual', methods=['GET'])
def api_cc_download_manual():
    """Descarga el Manual Operativo y Metodológico Paso a Paso en formato Word (.docx)."""
    try:
        docx_bytes = generate_manual_operativo_docx_bytes()
        io_stream = io.BytesIO(docx_bytes)
        io_stream.seek(0)
        filename = "Manual_Operativo_Paso_a_Paso_Cambio_Caracter_SKEL360.docx"
        return send_file(
            io_stream,
            as_attachment=True,
            download_name=filename,
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
    except Exception as e:
        print(f"[CC] Manual Download Error: {e}")
        return str(e), 500

