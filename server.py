"""DataRetail 360 · Chat de preguntas con IA (servidor local).

Sirve la página del chat (web/index.html) y recibe las preguntas en POST /ask. Cada pregunta pasa por
src/chat_ia.py: la IA escribe una consulta SQL, el programa la ejecuta en la base en modo solo lectura
y devuelve la respuesta con la tabla y la consulta usada.

La respuesta de /ask se envía por partes (Server-Sent Events) para que la página muestre el avance:
"armando la consulta", "ejecutando" y, al final, el resultado.

Uso:  python server.py        y abrir http://localhost:8765
      (o  uvicorn server:app --host 127.0.0.1 --port 8765)
"""
import json
import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src import chat_ia

RAIZ = Path(__file__).resolve().parent
PUERTO = 8765

app = FastAPI(title="DataRetail 360 · Chat con IA", docs_url=None, redoc_url=None)
# Dentro de Power BI la página corre en un marco aislado, que el navegador trata como "otro origen":
# sin CORS abierto, sus llamadas a /ask serían bloqueadas. El servidor solo escucha en este computador.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"],
                   allow_private_network=True)
app.mount("/assets", StaticFiles(directory=RAIZ / "assets"), name="assets")


class Pregunta(BaseModel):
    pregunta: str = Field(min_length=1, max_length=600)
    anteriores: list[tuple[str, str]] = Field(default_factory=list, max_length=12)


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


def responder(entrada: Pregunta):
    for tipo, valor in chat_ia.responder_por_pasos(entrada.pregunta.strip(), entrada.anteriores):
        if tipo == "estado":
            yield evento("estado", {"texto": valor})
        else:
            yield evento("resultado", {"estado": valor["estado"], "respuesta": valor["respuesta"],
                                       "sql": ordenar_sql(valor["sql"]) if valor["sql"] else "",
                                       "tabla": tabla_a_json(valor["tabla"]), "memoria": valor["memoria"]})


@app.get("/")
def pagina():
    return FileResponse(RAIZ / "web" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/estado")
def estado():
    """Lo que la página necesita saber antes de dejar preguntar."""
    return {"base": chat_ia.base_disponible(), "motor": chat_ia.motor(), "modelo": chat_ia.MODELO}


@app.post("/ask")
def ask(entrada: Pregunta):
    return StreamingResponse(responder(entrada), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    import uvicorn
    print(f"Chat con IA en http://localhost:{PUERTO}  (Ctrl+C para cerrarlo)")
    uvicorn.run(app, host="127.0.0.1", port=PUERTO, log_level="warning")
