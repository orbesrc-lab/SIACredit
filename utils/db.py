import os
import time
import threading
import httpx
from dotenv import load_dotenv
from supabase import create_client, Client, ClientOptions

load_dotenv()

url: str = os.getenv("SUPABASE_URL")
key: str = os.getenv("SUPABASE_KEY")

# Timeout equilibrado para Vercel (maxDuration=60s) + Supabase PostgREST / Storage:
# Antes era 8s fijos, lo cual cortaba peticiones legítimas en cold starts o escrituras grandes.
_postgrest_timeout = httpx.Timeout(30.0, connect=10.0, read=30.0, write=30.0, pool=10.0)
options = ClientOptions(
    postgrest_client_timeout=_postgrest_timeout,
    storage_client_timeout=60,
)
supabase: Client = create_client(url, key, options=options)

_TRANSIENT_ERR_MARKERS = (
    "timed out",
    "timeout",
    "readtimeout",
    "connecttimeout",
    "remoteprotocolerror",
    "connection reset",
    "reset by peer",
    "server disconnected",
    "temporarily unavailable",
    "connection aborted",
    "broken pipe",
    "502",
    "503",
    "504",
    "eof occurred",
)


def is_transient_db_error(exc: Exception) -> bool:
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(m in msg for m in _TRANSIENT_ERR_MARKERS)


def db_execute(fn, retries: int = 3, base_delay: float = 0.5, label: str = ""):
    """Ejecuta una operación contra Supabase con reintentos automáticos ante fallos transitorios de red/timeout."""
    last_exc = None
    for attempt in range(retries):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt < retries - 1 and is_transient_db_error(exc):
                delay = base_delay * (2 ** attempt)
                print(f"[Supabase Retry {attempt + 1}/{retries - 1}] {label}: {type(exc).__name__}: {exc} (esperando {delay:.1f}s)")
                time.sleep(delay)
                continue
            raise
    raise last_exc


_INST_CACHE_LOCK = threading.Lock()
_INST_CACHE_TTL = 300.0  # 5 minutos
_DEFAULT_INST_CACHE = {"id": None, "ts": 0.0}
_VALID_INST_CACHE = {}  # inst_id -> timestamp


def get_active_inst_id(requested_id=None):
    """Resuelve el inst_id activo usando caché TTL para evitar 1-3 consultas redundantes a Supabase por request."""
    now = time.time()
    try:
        if requested_id is not None and str(requested_id).strip() != "":
            req_int = int(requested_id)
            if req_int > 1:
                with _INST_CACHE_LOCK:
                    cached_ts = _VALID_INST_CACHE.get(req_int, 0.0)
                    if now - cached_ts < _INST_CACHE_TTL:
                        return req_int
                check = db_execute(
                    lambda: supabase.table('institution').select("id").eq("id", req_int).execute(),
                    retries=2,
                    label=f"check_inst_{req_int}"
                )
                if check.data:
                    with _INST_CACHE_LOCK:
                        _VALID_INST_CACHE[req_int] = now
                    return req_int

        with _INST_CACHE_LOCK:
            if _DEFAULT_INST_CACHE["id"] is not None and (now - _DEFAULT_INST_CACHE["ts"]) < _INST_CACHE_TTL:
                return _DEFAULT_INST_CACHE["id"]

        res = db_execute(
            lambda: supabase.table('factors').select("inst_id").limit(1).execute(),
            retries=2,
            label="default_inst_factors"
        )
        resolved = None
        if res.data:
            resolved = int(res.data[0]['inst_id'])
        else:
            res_inst = db_execute(
                lambda: supabase.table('institution').select("id").order("id", desc=True).limit(1).execute(),
                retries=2,
                label="default_inst_institution"
            )
            if res_inst.data:
                resolved = int(res_inst.data[0]['id'])

        if resolved is not None:
            with _INST_CACHE_LOCK:
                _DEFAULT_INST_CACHE["id"] = resolved
                _DEFAULT_INST_CACHE["ts"] = now
                _VALID_INST_CACHE[resolved] = now
            return resolved
    except Exception as e:
        print(f"Error resolving inst_id: {e}")
        with _INST_CACHE_LOCK:
            if _DEFAULT_INST_CACHE["id"] is not None:
                return _DEFAULT_INST_CACHE["id"]
    return 7


def resolve_inst_id(raw_value=None):
    """Evita evaluar get_active_inst_id() innecesariamente cuando ya se recibe un inst_id válido."""
    if raw_value is not None and str(raw_value).strip() != "":
        try:
            val = int(raw_value)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return get_active_inst_id()
