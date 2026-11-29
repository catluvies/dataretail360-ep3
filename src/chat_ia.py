"""Consultas en lenguaje natural sobre la capa Gold (Text-to-SQL con IA generativa).

Flujo de cada pregunta:
    1. La IA recibe la pregunta y la capa semántica (docs/capa_semantica.json) y devuelve una
       consulta SQL, o avisa que con estos datos no se puede responder.
    2. El programa ejecuta la consulta en la base, en modo solo lectura.
    3. El programa arma la respuesta con el resultado.

La IA solo conoce la estructura del modelo: nunca recibe filas de datos. La revisión de cada
respuesta la hace una persona, comparando la cifra con el dashboard y leyendo la consulta usada.

La IA se puede llamar de dos formas (variable DR360_MOTOR_IA, o automático):
    "claude"  con el comando `claude -p` de Claude Code, usando la sesión ya iniciada en el computador.
    "api"     con la API de Anthropic y la clave ANTHROPIC_API_KEY del archivo .env.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path

import pandas as pd

from . import config
from .storytelling import num

MODELO = "claude-opus-5-5"
MAX_FILAS = 200             # filas que se muestran como máximo
SEGUNDOS_MAX = 20           # tiempo máximo de una consulta en la base
SEGUNDOS_IA = 120           # tiempo máximo de espera a la IA
PREGUNTAS_DE_CONTEXTO = 4   # preguntas anteriores que se envían para entender "¿y en la zona Sur?"

REGLAS = """Traduces preguntas de negocio a SQL para la base SQLite de DataRetail 360.

Usa solo las vistas, tablas, métricas y reglas de la capa semántica que viene más abajo.
Los datos van del 1 de enero de 2025 al 30 de junio de 2026. Si la pregunta no indica un período,
usa el primer semestre de 2026 y dilo en la respuesta.

Devuelve un JSON con estos campos:
- puede_responder: true si la pregunta se puede responder con estos datos; false si no.
- sql: una sola consulta SELECT para SQLite. Vacío si puede_responder es false.
- respuesta: una frase corta en español que responde la pregunta. No conoces el resultado, así que
  escribe {nombre_de_columna} donde va cada valor; el programa lo reemplaza con la primera fila del
  resultado. Usa solo columnas que devuelve tu consulta y agrega tú las unidades ($, %, días).
  Ejemplo: "La venta neta del primer semestre de 2026 fue de ${venta_neta}."
  Si el resultado es una lista de varias filas, escribe una frase que la presente.
- motivo: si puede_responder es false, explica en una frase qué dato falta. Si es true, vacío.

No inventes tablas, columnas ni datos. Si la pregunta pide algo que el modelo no tiene, o no es
sobre estos datos, responde con puede_responder en false."""

ESQUEMA = {
    "type": "object",
    "properties": {
        "puede_responder": {"type": "boolean"},
        "sql": {"type": "string"},
        "respuesta": {"type": "string"},
        "motivo": {"type": "string"},
    },
    "required": ["puede_responder", "sql", "respuesta", "motivo"],
    "additionalProperties": False,
}
DECLINADA = {"puede_responder": False, "sql": "", "respuesta": "",
             "motivo": "La IA no procesó esta pregunta. Prueba a escribirla de otra forma."}


class ConsultaNoPermitida(Exception):
    """La consulta no es un único SELECT de solo lectura."""


class ErrorDeIA(Exception):
    """No se pudo obtener una respuesta de la IA. El mensaje ya está listo para mostrarse."""


# ------------------------------------------------------------------------------ configuración
def hay_clave() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY"))


def motor() -> str | None:
    """Con qué se llama a la IA: 'claude' (comando de Claude Code), 'api' o None si no hay ninguno."""
    elegido = (os.getenv("DR360_MOTOR_IA") or "").strip().lower()
    if elegido in ("claude", "api"):
        return elegido
    if shutil.which("claude"):
        return "claude"
    return "api" if hay_clave() else None


def base_disponible() -> bool:
    """La base Gold existe en este computador (se crea con el pipeline del proyecto)."""
    try:
        return os.path.exists(_ruta_base())
    except ConsultaNoPermitida:
        return False


@lru_cache(maxsize=1)
def instrucciones() -> str:
    """Reglas más la capa semántica. No cambia entre preguntas."""
    capa = (config.DOCS / "capa_semantica.json").read_text(encoding="utf-8")
    return f"{REGLAS}\n\nCapa semántica (JSON):\n{capa}"


# ----------------------------------------------------------------- paso 1: la IA escribe el SQL
def _con_error(pregunta: str, error_previo: str | None) -> str:
    if not error_previo:
        return pregunta
    return f"{pregunta}\n\nLa consulta anterior falló en SQLite con este error: {error_previo}\nCorrígela."


def escribir_sql(cliente, pregunta: str, anteriores=(), error_previo: str | None = None) -> dict:
    """Pide la consulta por la API. `anteriores` = [(pregunta, json de la respuesta)]."""
    mensajes = []
    for pregunta_previa, respuesta_previa in list(anteriores)[-PREGUNTAS_DE_CONTEXTO:]:
        mensajes += [{"role": "user", "content": pregunta_previa},
                     {"role": "assistant", "content": respuesta_previa}]
    mensajes.append({"role": "user", "content": _con_error(pregunta, error_previo)})

    respuesta = cliente.beta.messages.create(
        model=MODELO,
        max_tokens=16000,
        # Si el modelo declina una pregunta por sus filtros de seguridad, la API la reintenta en otro modelo.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=[{"type": "text", "text": instrucciones(), "cache_control": {"type": "ephemeral"}}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": ESQUEMA}},
        messages=mensajes,
    )
    if respuesta.stop_reason == "refusal":
        return dict(DECLINADA)
    texto = next(bloque.text for bloque in respuesta.content if bloque.type == "text")
    return json.loads(texto)


@lru_cache(maxsize=1)
def _carpeta_claude() -> Path:
    """Carpeta vacía donde corre `claude -p`: ahí solo está el archivo con las instrucciones."""
    carpeta = Path(tempfile.mkdtemp(prefix="dr360_chat_"))
    (carpeta / "instrucciones.txt").write_text(instrucciones(), encoding="utf-8")
    return carpeta


def escribir_sql_claude(pregunta: str, anteriores=(), error_previo: str | None = None) -> dict:
    """Pide la consulta con el comando `claude -p`, sin herramientas: la IA solo puede escribir texto."""
    ejecutable = shutil.which("claude")
    if not ejecutable:
        raise ErrorDeIA("No se encontró el comando `claude`. Instala Claude Code e inicia sesión.")
    partes = []
    for pregunta_previa, respuesta_previa in list(anteriores)[-PREGUNTAS_DE_CONTEXTO:]:
        partes.append(f"Pregunta anterior: {pregunta_previa}\nTu respuesta: {respuesta_previa}")
    partes.append(f"Pregunta: {_con_error(pregunta, error_previo)}")
    carpeta = _carpeta_claude()
    orden = [ejecutable, "-p", "--output-format", "json", "--model", MODELO,
             "--system-prompt-file", str(carpeta / "instrucciones.txt"),
             "--json-schema", json.dumps(ESQUEMA),
             "--tools", "",                      # sin herramientas: no lee archivos ni ejecuta comandos
             "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]
    try:
        proceso = subprocess.run(orden, input="\n\n".join(partes), capture_output=True, text=True, encoding="utf-8",
                                 cwd=carpeta, timeout=SEGUNDOS_IA)
    except subprocess.TimeoutExpired:
        raise ErrorDeIA("La IA tardó demasiado en responder. Vuelve a intentarlo.") from None
    try:
        salida = json.loads(proceso.stdout)
    except json.JSONDecodeError:
        detalle = ((proceso.stderr or proceso.stdout or "sin detalle").strip().splitlines() or ["sin detalle"])[-1][:200]
        raise ErrorDeIA(f"El comando `claude` no respondió. Revisa que la sesión esté iniciada. ({detalle})") from None
    if salida.get("is_error"):
        raise ErrorDeIA(f"La IA devolvió un error: {str(salida.get('result'))[:200]}")
    propuesta = salida.get("structured_output")
    if not isinstance(propuesta, dict):
        try:
            propuesta = json.loads(salida.get("result") or "")
        except (TypeError, json.JSONDecodeError):
            return dict(DECLINADA)
    return {campo: propuesta.get(campo, False if campo == "puede_responder" else "") for campo in ESQUEMA["required"]}


def _proponer(cliente, pregunta, anteriores, error_previo=None) -> dict:
    """Llama a la IA con el motor que corresponda y traduce sus errores a mensajes para mostrar."""
    if cliente is None and motor() == "claude":
        return escribir_sql_claude(pregunta, anteriores, error_previo)
    if cliente is None and not hay_clave():
        raise ErrorDeIA("No hay cómo llamar a la IA: falta el comando `claude` o la clave ANTHROPIC_API_KEY en .env.")
    import anthropic
    try:
        return escribir_sql(cliente or anthropic.Anthropic(), pregunta, anteriores, error_previo)
    except anthropic.AuthenticationError:
        raise ErrorDeIA("La clave de la API no es válida. Revisa ANTHROPIC_API_KEY en el archivo .env.") from None
    except anthropic.PermissionDeniedError:
        raise ErrorDeIA("La clave de la API no tiene permiso para usar este modelo.") from None
    except anthropic.RateLimitError:
        raise ErrorDeIA("Se alcanzó el límite de uso de la API. Espera un momento y vuelve a preguntar.") from None
    except anthropic.APIStatusError as error:
        raise ErrorDeIA(f"La API respondió con un error ({error.status_code}): {error.message}") from None
    except anthropic.APIConnectionError:
        raise ErrorDeIA("No se pudo conectar con la API. Revisa la conexión a internet.") from None


# ------------------------------------------------------------ paso 2: se ejecuta el SQL
def _ruta_base() -> str:
    prefijo = "sqlite:///"
    if not config.DWH_URL.startswith(prefijo):
        raise ConsultaNoPermitida("El chat solo funciona con la base SQLite del proyecto.")
    return config.DWH_URL[len(prefijo):]


def ejecutar_sql(sql: str) -> pd.DataFrame:
    """Ejecuta un único SELECT en modo solo lectura, con límite de tiempo y de filas."""
    consulta = sql.strip().rstrip(";").strip()
    if not re.match(r"(?is)^\s*(select|with)\b", consulta) or ";" in consulta:
        raise ConsultaNoPermitida("Solo se permite una consulta SELECT.")
    conexion = sqlite3.connect(f"file:{_ruta_base()}?mode=ro", uri=True)
    try:
        limite = time.monotonic() + SEGUNDOS_MAX
        conexion.set_progress_handler(lambda: time.monotonic() > limite, 50_000)
        cursor = conexion.execute(consulta)
        columnas = [c[0] for c in cursor.description]
        return pd.DataFrame(cursor.fetchmany(MAX_FILAS), columns=columnas)
    finally:
        conexion.close()


# ------------------------------------------------------ paso 3: se arma la respuesta
def formato(valor) -> str:
    """Formato chileno: punto para miles y coma para decimales."""
    if hasattr(valor, "item"):
        valor = valor.item()            # los números de pandas pasan a int o float de Python
    if valor is None or (isinstance(valor, float) and pd.isna(valor)):
        return "sin dato"
    if isinstance(valor, bool) or not isinstance(valor, (int, float)):
        return str(valor)
    if float(valor).is_integer():
        entero = int(valor)
        return num(entero) if abs(entero) >= 10_000 else str(entero)   # 2026 no lleva punto de miles
    return num(valor, 2).rstrip("0").rstrip(",")


def completar(plantilla: str, tabla: pd.DataFrame) -> str:
    """Reemplaza cada {columna} de la frase por su valor en la primera fila del resultado."""
    if tabla.empty:
        return "La consulta no devolvió filas."
    fila = tabla.iloc[0]
    marcadores = re.findall(r"\{(\w+)\}", plantilla)
    if any(m not in tabla.columns for m in marcadores):
        return "Este es el resultado de la consulta:"
    return re.sub(r"\{(\w+)\}", lambda m: formato(fila[m.group(1)]), plantilla)


# ----------------------------------------------------------------------------- flujo completo
def responder_por_pasos(pregunta: str, anteriores=(), cliente=None):
    """Genera ('estado', texto) mientras avanza y termina con ('resultado', dict).

    El dict tiene {estado, respuesta, sql, tabla, memoria}. estado: 'respondida', 'sin_datos'
    (la IA dice que no se puede responder) o 'error'. memoria: lo que se guarda para dar contexto
    a la pregunta siguiente.
    """
    resultado = {"estado": "error", "respuesta": "", "sql": "", "tabla": None, "memoria": None}
    propuesta = {"sql": ""}
    try:
        yield "estado", "La IA está armando la consulta…"
        propuesta = _proponer(cliente, pregunta, anteriores)
        tabla = None
        if propuesta["puede_responder"] and propuesta["sql"].strip():
            yield "estado", "Ejecutando la consulta en la base…"
            try:
                tabla = ejecutar_sql(propuesta["sql"])
            except sqlite3.Error as error:
                # Un segundo intento: la IA recibe el error de SQLite y corrige su consulta.
                yield "estado", "La consulta falló. La IA la está corrigiendo…"
                propuesta = _proponer(cliente, pregunta, anteriores, error_previo=str(error))
                tabla = ejecutar_sql(propuesta["sql"]) if propuesta["puede_responder"] else None
    except ErrorDeIA as error:
        yield "resultado", resultado | {"respuesta": str(error)}
        return
    except ConsultaNoPermitida as error:
        yield "resultado", resultado | {"respuesta": f"No se ejecutó la consulta: {error}", "sql": propuesta["sql"]}
        return
    except sqlite3.Error as error:
        yield "resultado", resultado | {"respuesta": f"La consulta falló en la base: {error}", "sql": propuesta["sql"]}
        return

    memoria = (pregunta, json.dumps(propuesta, ensure_ascii=False))
    if tabla is None:
        motivo = propuesta["motivo"] or "Con estos datos no se puede responder esa pregunta."
        yield "resultado", resultado | {"estado": "sin_datos", "respuesta": motivo, "memoria": memoria}
    else:
        yield "resultado", resultado | {"estado": "respondida", "respuesta": completar(propuesta["respuesta"], tabla),
                                        "sql": propuesta["sql"].strip(), "tabla": tabla, "memoria": memoria}


def responder(pregunta: str, anteriores=(), cliente=None) -> dict:
    """Lo mismo que responder_por_pasos, pero devuelve solo el resultado final."""
    for tipo, valor in responder_por_pasos(pregunta, anteriores, cliente):
        if tipo == "resultado":
            return valor
