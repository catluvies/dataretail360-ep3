# DataRetail 360 · EP3

IDY1102 Estructuras y Visualización de Datos · Sección 003D
Anyara Rosso · Robert Groom

Pipeline ETL en Python que integra las fuentes del caso DataRetail 360 en un modelo dimensional,
siguiendo la arquitectura Medallion: Bronze (dato crudo) → Silver (dato limpio) → Gold (modelo dimensional).

El modelo es una **constelación de dos hechos** que comparten las dimensiones conformadas
fecha, producto y sucursal (Bus Matrix de la EP1):

| Hecho | Tipo | Grano | Dimensiones |
|---|---|---|---|
| `fact_ventas` | Transaccional | Una línea de producto de cada boleta o pedido | fecha, producto, sucursal, canal, cliente |
| `fact_inventario` | Snapshot periódico diario | El stock de un producto, en una sucursal, por día | fecha, producto, sucursal |

KPIs oficiales (`docs/Ficha_KPI_DataRetail360.xlsx`), dos por hecho:

| ID | KPI | Hecho | Vista |
|---|---|---|---|
| K1 | Venta neta mensual | `fact_ventas` | `vw_kpi_mensual` |
| K2 | Ticket promedio | `fact_ventas` | `vw_kpi_mensual` |
| K3 | Tasa de quiebre de stock | `fact_inventario` | `vw_kpi_inventario_mensual` |
| K4 | Días de cobertura | `fact_inventario` | `vw_kpi_inventario_mensual` |

## Qué hay

| Carpeta | Contenido |
|---|---|
| `src/` | Código del pipeline: generador de datos, capas Bronze, Silver y Gold, validaciones |
| `sql/` | Esquema de Gold y vistas para consultar ventas e inventario |
| `notebooks/` | `EP3_evidencias.ipynb`: el pipeline ejecutado paso a paso, con sus resultados · `3.2_storytelling_ventas_inventario.ipynb`: gráficos y narrativa · `EP5_validacion_ia.ipynb`: consultas en lenguaje natural con IA, comprobadas contra la base |
| `docs/` | Modelo (imagen y archivo de Draw.io), arquitectura, capa semántica, diccionario y Ficha de KPI |

## Cómo ejecutarlo

Requiere Python 3.11.

```bash
pip install pandas sqlalchemy pyarrow matplotlib jupyter
python -m src.generar_fuentes
python -m src.pipeline --todo --reiniciar
python -m src.documentacion
```

El primer comando crea los datos de prueba del caso (ocho archivos por lote, incluido el inventario
diario) y el segundo los carga en las tres capas. Cada lote termina con `EXITOSA` en el log y
14 validaciones `OK` (9 de ventas y 5 de inventario, entre ellas la cuadratura de unidades vendidas
entre los dos hechos). El tercero regenera los diagramas y el diccionario de `docs/` desde el
esquema real de Gold.
Después se puede abrir `notebooks/EP3_evidencias.ipynb` para ver la evidencia.

`generar_fuentes` sobrescribe `data/fuentes/`: los cambios hechos a mano en una fuente (por ejemplo,
en el CRM) se pierden si no se respaldan antes.

### Altas, cambios y bajas de clientes (SCD tipo 2)

El CRM de cada lote (`data/fuentes/lote_N/crm_clientes.db`, tabla `clientes`) es una foto completa.
Al volver a cargar el lote más reciente, `dim_cliente` queda así:

| En el CRM | En `dim_cliente` |
|---|---|
| Cliente nuevo | Versión 1, vigente. Si el RUT no es válido se rechaza y queda en `etl_rechazos` |
| Cambia la comuna o el segmento | Se cierra la versión vigente y se abre otra, que rige desde la fecha de actualización del CRM o, si el CRM no fechó el cambio, desde el día de la carga |
| El cliente ya no viene | No se borra: se cierra su versión vigente y queda sin versión actual. Sus ventas siguen enlazadas |

Reprocesar un lote anterior al último cargado no modifica las dimensiones.

## Actividad 3.2 · Storytelling con datos

```bash
pip install plotly kaleido streamlit anthropic
python -m src.storytelling        # gráficos (HTML + PNG) y narrativa SCI en docs/storytelling/
streamlit run app.py              # app con los 4 KPIs, los 3 gráficos, la tabla de productos en quiebre y 4 filtros
```

`notebooks/3.2_storytelling_ventas_inventario.ipynb` tiene los tres gráficos con título-mensaje y la
narrativa SCI. Todos los cálculos están en `src/storytelling.py`, así el notebook y la app usan una
sola definición de cada KPI.

## Dashboard

El dashboard es la app de Streamlit (`app.py`). `docs/dashboard_bi.md` describe qué muestra, por qué
está ordenado así y las cifras de control para revisarlo. El wireframe está en
`docs/excalidraw/dashboard_bi_wireframe.png`, y los diagramas y fichas visuales de KPIs, en `docs/excalidraw/`.
Las capturas del dashboard funcionando están en `docs/dashboard/`.

## Consultas con IA

El proyecto tiene un chat para hacer preguntas en lenguaje natural sobre la capa Gold. Es una página
local que se abre en el navegador, o dentro del dashboard de Power BI, y trabaja con los mismos
datos que el dashboard: por eso las cifras se pueden comparar.

```bash
pip install fastapi uvicorn
python server.py                  # abre el chat en http://localhost:8765
```

| Archivo | Qué hace |
|---|---|
| `server.py` | Servidor local (FastAPI). Sirve la página y recibe las preguntas en `POST /ask` |
| `web/index.html` | La página del chat: una sola página, sin instalación |
| `src/chat_ia.py` | La lógica: pide la consulta a la IA, la ejecuta y arma la respuesta |

Cada pregunta sigue tres pasos:

1. La IA (Claude Opus 5.5) recibe la pregunta y `docs/capa_semantica.json`, y devuelve una consulta
   SQL. Si el modelo no tiene el dato, lo dice y no entrega consulta.
2. El programa ejecuta esa consulta sobre la capa Gold en modo solo lectura: acepta un único
   `SELECT`, con límite de tiempo y de filas.
3. El programa arma la respuesta con el resultado y la muestra junto a la tabla y a la consulta usada.

La IA se llama con el comando `claude -p` de Claude Code, que usa la sesión ya iniciada en el
computador y corre sin herramientas: solo puede escribir texto. Si ese comando no está instalado, el
chat usa la API de Anthropic con la clave `ANTHROPIC_API_KEY` del archivo `.env`, que no se sube a
GitHub.

Las conversaciones se guardan en este computador (`data/chat/`, que no se sube a GitHub) y aparecen en
una lista al costado. Por eso el chat no se pierde al recargar la página ni al cambiar de página en
Power BI.

La IA no valida sus respuestas. Eso lo hacemos nosotros: comparamos la cifra con la que muestra el
dashboard y leemos la consulta para ver qué vista usó, qué filtro de fechas aplicó y cómo calculó.

Para verlo dentro de Power BI se usa el objeto visual "HTML Content" con una medida que apunta a la
página del chat:

```
Chat IA = "<iframe src='http://localhost:8765' style='width:100%;height:96vh;border:0'></iframe>"
```

`notebooks/EP5_validacion_ia.ipynb` tiene la primera prueba, hecha a mano en el chat de la herramienta:
seis preguntas de negocio, el SQL que entregó, su resultado sobre la capa Gold, la comparación con
nuestra cifra de control y lo que encontramos al revisarlo.

## Uso ético de los datos y de la IA

Los datos del proyecto son de prueba: los crea `src/generar_fuentes.py` y no corresponden a personas
reales. Aun así los tratamos como si lo fueran. El RUT de cada cliente se reemplaza por un seudónimo
(un hash con una sal secreta, que se lee de una variable de entorno y no se sube al repositorio), y el
nombre, el correo y el teléfono no llegan a la capa Gold, que es la que usan el dashboard y las
consultas. Con la IA seguimos la misma idea: la herramienta solo recibe la capa semántica, que
describe la estructura del modelo, y nunca filas de datos. En el chat la consulta se
ejecuta en nuestro computador y la respuesta se arma ahí mismo, sin enviar el resultado a la IA. En
la prueba del notebook, el SQL que entregó se pegó sin corregir para no esconder errores, y cada
resultado se comparó con una cifra de control antes de usarlo. Dejamos anotado qué herramienta usamos, en qué fecha y qué salió mal en la
prueba, porque una respuesta de la IA que nadie revisó no debería llegar a quien toma decisiones.

## Referencias

- Anthropic. (2026). *Claude Opus 5.5* [Modelo de lenguaje de gran tamaño]. https://claude.ai
- Banco Central de Chile. (s. f.). *Política monetaria*. Recuperado el 26 de noviembre de 2026, de https://www.bcentral.cl/areas/politica-monetaria
- Databricks. (s. f.). *What is medallion architecture?* Recuperado el 26 de noviembre de 2026, de https://www.databricks.com/glossary/medallion-architecture
- Few, S. (2013). *Information dashboard design: Displaying data for at-a-glance monitoring* (2.ª ed.). Analytics Press.
- Kimball, R., & Ross, M. (2013). *The data warehouse toolkit: The definitive guide to dimensional modeling* (3.ª ed.). Wiley.
- Knaflic, C. N. (2015). *Storytelling with data: A data visualization guide for business professionals*. Wiley.
- Plotly Technologies Inc. (s. f.). *Plotly open source graphing library for Python*. Recuperado el 26 de noviembre de 2026, de https://plotly.com/python/
- Streamlit. (s. f.). *Streamlit documentation*. Recuperado el 26 de noviembre de 2026, de https://docs.streamlit.io/
- World Wide Web Consortium. (2025). *Web Content Accessibility Guidelines (WCAG) 2.1*. https://www.w3.org/TR/WCAG21/
