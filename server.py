"""DataRetail 360 · Chat de preguntas con IA (servidor local).

Sirve la página del chat (web/index.html) y recibe las preguntas en POST /ask. Cada pregunta pasa por
src/chat_ia.py: la IA escribe una consulta SQL, el programa la ejecuta en la base en modo solo lectura
y devuelve la respuesta con la tabla y la consulta usada.

Las conversaciones se guardan en este computador (data/chat/conversaciones.json). Así la página puede
recargarse, por ejemplo al cambiar de página en Power BI, sin perder lo conversado.

La respuesta de /ask se envía por partes (Server-Sent Events) para que la página muestre el avance:
"armando la consulta", "ejecutando" y, al final, el resultado.

Uso:  python server.py        y abrir http://localhost:8765
      (o  uvicorn server:app --host 127.0.0.1 --port 8765)
"""
import json
import queue
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src import chat_ia

RAIZ = Path(__file__).resolve().parent
PUERTO = 8765
ARCHIVO = RAIZ / "data" / "chat" / "conversaciones.json"

app = FastAPI(title="DataRetail 360 · Chat con IA", docs_url=None, redoc_url=None)
# Dentro de Power BI la página corre en un marco aislado, que el navegador trata como "otro origen":
# sin CORS abierto, sus llamadas serían bloqueadas. El servidor solo escucha en este computador.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"],
                   allow_private_network=True)
app.mount("/assets", StaticFiles(directory=RAIZ / "assets"), name="assets")


# ------------------------------------------------------------------------ conversaciones guardadas
class Almacen:
    """Conversaciones en memoria, con copia en un archivo JSON. Un solo usuario: este computador."""

    def __init__(self, archivo: Path):
        self.archivo, self.candado = archivo, threading.Lock()
        self.conversaciones, self.activa = {}, None
        if archivo.exists():
            try:
                datos = json.loads(archivo.read_text(encoding="utf-8"))
                self.conversaciones, self.activa = datos.get("conversaciones", {}), datos.get("activa")
            except (json.JSONDecodeError, OSError):
                pass
        for conversacion in self.conversaciones.values():       # nada queda "pensando" tras reiniciar el servidor
            conversacion["en_curso"] = False

    def _guardar(self):
        self.archivo.parent.mkdir(parents=True, exist_ok=True)
        temporal = self.archivo.with_suffix(".tmp")
        temporal.write_text(json.dumps({"activa": self.activa, "conversaciones": self.conversaciones},
                                       ensure_ascii=False), encoding="utf-8")
        temporal.replace(self.archivo)

    def resumen(self) -> list[dict]:
        orden = sorted(self.conversaciones.values(), key=lambda c: c["actualizada"], reverse=True)
        return [{"id": c["id"], "titulo": c["titulo"], "actualizada": c["actualizada"],
                 "preguntas": sum(1 for m in c["mensajes"] if m["rol"] == "persona")} for c in orden]

    def estado(self) -> dict:
        with self.candado:
            actual = self.conversaciones.get(self.activa)
            return {"activa": self.activa if actual else None, "lista": self.resumen(),
                    "mensajes": actual["mensajes"] if actual else [], "en_curso": bool(actual and actual["en_curso"])}

    def abrir(self, identificador: str) -> None:
        with self.candado:
            if identificador not in self.conversaciones:
                raise KeyError(identificador)
            self.activa = identificador
            self._guardar()

    def nueva(self) -> None:
        with self.candado:
            self.activa = None
            self._guardar()

    def borrar(self, identificador: str) -> None:
        with self.candado:
            self.conversaciones.pop(identificador, None)
            if self.activa == identificador:
                self.activa = None
            self._guardar()

    def preguntar(self, identificador: str | None, pregunta: str) -> tuple[str, list]:
        """Anota la pregunta y devuelve (id de la conversación, contexto para la IA)."""
        with self.candado:
            conversacion = self.conversaciones.get(identificador) if identificador else None
            if conversacion is None:
                conversacion = {"id": uuid.uuid4().hex[:10], "titulo": pregunta[:60], "mensajes": [], "memoria": [],
                                "en_curso": False, "actualizada": ""}
                self.conversaciones[conversacion["id"]] = conversacion
            if conversacion["en_curso"]:
                raise RuntimeError("Esta conversación todavía está esperando una respuesta.")
            conversacion["mensajes"].append({"rol": "persona", "texto": pregunta})
            conversacion["en_curso"], conversacion["actualizada"] = True, datetime.now().isoformat(timespec="seconds")
            self.activa = conversacion["id"]
            self._guardar()
            return conversacion["id"], list(conversacion["memoria"])

    def responder(self, identificador: str, mensaje: dict, memoria) -> None:
        with self.candado:
            conversacion = self.conversaciones.get(identificador)
            if conversacion is None:
                return
            conversacion["mensajes"].append(mensaje)
            if memoria:
                conversacion["memoria"].append(list(memoria))
            conversacion["en_curso"], conversacion["actualizada"] = False, datetime.now().isoformat(timespec="seconds")
            self._guardar()


almacen = Almacen(ARCHIVO)


# ------------------------------------------------------------------------------- preguntas
class Pregunta(BaseModel):
    pregunta: str = Field(min_length=1, max_length=600)
    conversacion: str | None = Field(default=None, max_length=40)


def evento(tipo: str, datos: dict) -> str:
    return f"event: {tipo}\ndata: {json.dumps(datos, ensure_ascii=False)}\n\n"


def ordenar_sql(sql: str) -> str:
    """Para mostrarla: si la consulta viene en una sola línea, corta antes de cada cláusula principal."""
    if "\n" in sql.strip():
        return sql.strip()
    clausulas = r"\b(FROM|LEFT JOIN|INNER JOIN|JOIN|WHERE|GROUP BY|HAVING|ORDER BY|LIMIT|UNION ALL|UNION)\b"
    return re.sub(rf"\s+{clausulas}", lambda m: "\n" + m.group(1), sql.strip(), flags=re.IGNORECASE)


def tabla_a_json(tabla) -> dict | None:
    """La tabla del resultado con los números ya en formato chileno."""
    if tabla is None:
        return None
    numericas = [str(tipo).startswith(("int", "float")) for tipo in tabla.dtypes]
    filas = [[chat_ia.formato(valor) for valor in fila] for fila in tabla.itertuples(index=False)]
    return {"columnas": list(tabla.columns), "numericas": numericas, "filas": filas}


def trabajar(identificador: str, pregunta: str, memoria: list, avisos: queue.Queue) -> None:
    """Obtiene la respuesta y la guarda. Corre aparte: termina aunque la página se haya cerrado."""
    mensaje, recuerdo = {"rol": "ia", "estado": "error", "texto": "No se pudo obtener la respuesta.", "tabla": None, "sql": ""}, None
    try:
        for tipo, valor in chat_ia.responder_por_pasos(pregunta, memoria):
            if tipo == "estado":
                avisos.put(("estado", {"texto": valor}))
            else:
                mensaje = {"rol": "ia", "estado": valor["estado"], "texto": valor["respuesta"],
                           "tabla": tabla_a_json(valor["tabla"]), "sql": ordenar_sql(valor["sql"]) if valor["sql"] else ""}
                recuerdo = valor["memoria"]
    except Exception as error:                                   # cualquier falla queda escrita en el chat
        mensaje["texto"] = f"No se pudo obtener la respuesta: {error}"
    almacen.responder(identificador, mensaje, recuerdo)
    avisos.put(("resultado", mensaje))


@app.post("/ask")
def ask(entrada: Pregunta):
    pregunta = entrada.pregunta.strip()
    try:
        identificador, memoria = almacen.preguntar(entrada.conversacion, pregunta)
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None
    avisos: queue.Queue = queue.Queue()
    threading.Thread(target=trabajar, args=(identificador, pregunta, memoria, avisos), daemon=True).start()

    def flujo():
        yield evento("conversacion", {"id": identificador})
        while True:
            tipo, datos = avisos.get()
            yield evento(tipo, datos)
            if tipo == "resultado":
                break

    return StreamingResponse(flujo(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- página y estado
@app.get("/")
def pagina():
    return FileResponse(RAIZ / "web" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/estado")
def estado():
    """Lo que la página necesita al abrirse: si se puede preguntar y las conversaciones guardadas."""
    return {"base": chat_ia.base_disponible(), "motor": chat_ia.motor(), "modelo": chat_ia.MODELO} | almacen.estado()


@app.post("/conversaciones/nueva")
def conversacion_nueva():
    almacen.nueva()
    return almacen.estado()


@app.post("/conversaciones/{identificador}/abrir")
def conversacion_abrir(identificador: str):
    try:
        almacen.abrir(identificador)
    except KeyError:
        raise HTTPException(status_code=404, detail="Esa conversación ya no existe.") from None
    return almacen.estado()


@app.post("/conversaciones/{identificador}/borrar")
def conversacion_borrar(identificador: str):
    almacen.borrar(identificador)
    return almacen.estado()


if __name__ == "__main__":
    import uvicorn
    print(f"Chat con IA en http://localhost:{PUERTO}  (Ctrl+C para cerrarlo)")
    uvicorn.run(app, host="127.0.0.1", port=PUERTO, log_level="warning")
