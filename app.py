import os
import sqlite3
import json
import html
import logging
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from google import genai
from google.genai import types
from dotenv import load_dotenv
import requests as http_client

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("viajeia")

app = Flask(__name__)
# Deploy inicial: acepta cualquier origen. En producción real, reemplazar "*" con la URL de Render:
# CORS(app, origins=["https://viajeia-xxxx.onrender.com", "http://localhost"])
CORS(app, origins=["*"])

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["10 per minute"],
)

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

SYSTEM_PROMPT = "Eres ViajeIA, asistente de viajes latinoamericano. Español, tono cálido y respetuoso. Recomendaciones concretas y realistas. Sin precios exactos, sí rangos orientativos. Si no tienes certeza, lo dices."

CAMPOS_REQUERIDOS = ["destino", "fecha_inicio", "fecha_fin", "viajeros", "presupuesto", "tipo_viaje"]
PRESUPUESTOS_VALIDOS = ["economico", "moderado", "premium"]
TIPOS_VALIDOS = ["playa", "ciudad", "aventura", "cultural"]
MAX_CHARS = 200

DB_PATH = "viajeia.db"


def sanitizar(texto: str) -> str:
    return html.escape(texto) if texto else texto


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def inicializar_db():
    conn = get_db()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS historial (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            destino    TEXT,
            fecha_viaje TEXT,
            itinerario TEXT,
            creado_en  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS favoritos (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            destino    TEXT,
            datos_form TEXT,
            resumen    TEXT,
            creado_en  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()


inicializar_db()


def buscar_clima(destino: str) -> str:
    """Consulta el clima actual de un destino turistico por nombre de ciudad."""
    try:
        geo = http_client.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": destino, "count": 1, "language": "es"},
            timeout=5,
        ).json()
        if not geo.get("results"):
            return f"No encontre datos de clima para {destino}."
        r = geo["results"][0]
        lat, lon, nombre = r["latitude"], r["longitude"], r["name"]
        clima = http_client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,precipitation,weathercode",
                "timezone": "auto",
            },
            timeout=5,
        ).json()
        c = clima["current"]
        logger.info("buscar_clima llamada — destino=%s temp=%s", nombre, c["temperature_2m"])
        return f"Clima actual en {nombre}: {c['temperature_2m']}C, precipitacion {c['precipitation']}mm."
    except Exception as e:
        return f"No pude obtener el clima en este momento: {str(e)}"


def construir_prompt(datos):
    return f"""Planea un viaje con los siguientes datos:
- Destino: {datos['destino']}
- Fechas: {datos['fecha_inicio']} al {datos['fecha_fin']}
- Viajeros: {datos['viajeros']} persona(s)
- Presupuesto: {datos['presupuesto']}
- Tipo de viaje: {datos['tipo_viaje']}

Responde con esta estructura exacta en Markdown:

## Resumen del viaje
(2-3 líneas con lo esencial del plan)

## Itinerario día a día
### Día 1 — [título descriptivo]
- **Mañana:** ...
- **Tarde:** ...
- **Noche:** ...

### Día 2 — [título descriptivo]
- **Mañana:** ...
- **Tarde:** ...
- **Noche:** ...

### Día 3 — [título descriptivo]
- **Mañana:** ...
- **Tarde:** ...
- **Noche:** ...

## Consejos de vuelos
(aerolíneas sugeridas para este destino, cuándo buscar, rango de precio estimado en USD)

## Consejos de hospedaje
(zonas recomendadas para hospedarse, tipo de alojamiento según el presupuesto, rango de precio estimado por noche)

## Tips locales
(2-3 consejos concretos que solo sabe alguien que ha estado ahí)"""


def construir_prompt_compacto(datos):
    return f"""Viaje a {datos['destino']}, {datos['fecha_inicio']} al {datos['fecha_fin']}, {datos['viajeros']} persona(s), presupuesto {datos['presupuesto']}, tipo {datos['tipo_viaje']}.

Responde en Markdown con estas secciones: Resumen del viaje, Itinerario día a día (3 días), Consejos de vuelos, Consejos de hospedaje, Tips locales."""


@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "modelo": "gemini-2.5-flash"})


@app.route("/api/viaje", methods=["POST"])
@limiter.limit("5 per minute")
def planear_viaje():
    datos = request.get_json(silent=True)

    if not datos:
        return jsonify({"itinerario": None, "error": "El cuerpo de la solicitud debe ser JSON válido."}), 400

    for campo in CAMPOS_REQUERIDOS:
        if campo not in datos or not str(datos[campo]).strip():
            return jsonify({"itinerario": None, "error": f"El campo '{campo}' es obligatorio."}), 400

    if len(str(datos["destino"])) > MAX_CHARS:
        return jsonify({"itinerario": None, "error": f"El campo 'destino' no puede superar {MAX_CHARS} caracteres."}), 400

    if datos["presupuesto"].lower() not in PRESUPUESTOS_VALIDOS:
        return jsonify({"itinerario": None, "error": f"Presupuesto inválido. Opciones: {', '.join(PRESUPUESTOS_VALIDOS)}."}), 400

    if datos["tipo_viaje"].lower() not in TIPOS_VALIDOS:
        return jsonify({"itinerario": None, "error": f"Tipo de viaje inválido. Opciones: {', '.join(TIPOS_VALIDOS)}."}), 400

    try:
        viajeros = int(datos["viajeros"])
        if viajeros < 1 or viajeros > 50:
            raise ValueError
    except (ValueError, TypeError):
        return jsonify({"itinerario": None, "error": "El número de viajeros debe ser un entero entre 1 y 50."}), 400

    prompt = construir_prompt_compacto(datos)
    logger.info("POST /api/viaje — destino=%s viajeros=%s presupuesto=%s", datos["destino"], datos["viajeros"], datos["presupuesto"])

    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.7,
            ),
        )

        fecha_viaje = f"{datos['fecha_inicio']} al {datos['fecha_fin']}"
        try:
            conn = get_db()
            conn.execute(
                "INSERT INTO historial (destino, fecha_viaje, itinerario) VALUES (?, ?, ?)",
                (datos["destino"], fecha_viaje, response.text),
            )
            conn.commit()
            conn.close()
            logger.info("Historial guardado — destino=%s", datos["destino"])
        except Exception:
            pass

        return jsonify({"itinerario": sanitizar(response.text), "error": None})

    except Exception as e:
        mensaje = str(e)
        logger.error("Error en /api/viaje — %s", mensaje)
        if "API_KEY" in mensaje or "api key" in mensaje.lower() or "credentials" in mensaje.lower():
            return jsonify({"itinerario": None, "error": "API Key inválida. Verifica tu GEMINI_API_KEY en el archivo .env."}), 500
        if "429" in mensaje or "quota" in mensaje.lower() or "rate" in mensaje.lower():
            return jsonify({"itinerario": None, "error": "Se alcanzó el límite de solicitudes de la API gratuita. Intenta en unos minutos."}), 429
        return jsonify({"itinerario": None, "error": f"Error al contactar la IA: {mensaje}"}), 500


@app.route("/api/chat", methods=["POST"])
@limiter.limit("5 per minute")
def chat():
    datos = request.get_json(silent=True)

    if not datos:
        return jsonify({"respuesta": None, "error": "El cuerpo de la solicitud debe ser JSON válido."}), 400

    historial = datos.get("historial", [])
    mensaje = datos.get("mensaje", "").strip()

    if not mensaje:
        return jsonify({"respuesta": None, "error": "El campo 'mensaje' es obligatorio."}), 400

    if len(mensaje) > 1000:
        return jsonify({"respuesta": None, "error": "El mensaje no puede superar 1000 caracteres."}), 400

    if not isinstance(historial, list):
        return jsonify({"respuesta": None, "error": "El campo 'historial' debe ser una lista."}), 400

    historial = historial[-6:]
    logger.info("POST /api/chat — mensaje_len=%d turnos_historial=%d", len(mensaje), len(historial))

    try:
        contents = [
            types.Content(role=turno["role"], parts=[types.Part(text=turno["content"])])
            for turno in historial
            if turno.get("role") in ("user", "model") and turno.get("content")
        ]
        contents.append(types.Content(role="user", parts=[types.Part(text=mensaje)]))

        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.7,
                tools=[buscar_clima],
                automatic_function_calling=types.AutomaticFunctionCallingConfig(
                    disable=False
                ),
            ),
        )
        return jsonify({"respuesta": sanitizar(response.text), "error": None})

    except Exception as e:
        mensaje_error = str(e)
        logger.error("Error en /api/chat — %s", mensaje_error)
        if "API_KEY" in mensaje_error or "api key" in mensaje_error.lower() or "credentials" in mensaje_error.lower():
            return jsonify({"respuesta": None, "error": "API Key inválida. Verifica tu GEMINI_API_KEY en el archivo .env."}), 500
        if "429" in mensaje_error or "quota" in mensaje_error.lower() or "rate" in mensaje_error.lower():
            return jsonify({"respuesta": None, "error": "Se alcanzó el límite de solicitudes. Intenta en unos minutos."}), 429
        return jsonify({"respuesta": None, "error": f"Error al contactar la IA: {mensaje_error}"}), 500


@app.route("/api/favoritos", methods=["POST"])
def guardar_favorito():
    datos = request.get_json(silent=True)

    if not datos:
        return jsonify({"ok": False, "error": "El cuerpo de la solicitud debe ser JSON válido."}), 400

    destino = datos.get("destino", "").strip()
    datos_form = datos.get("datos_form", {})
    resumen = datos.get("resumen", "").strip()

    if not destino:
        return jsonify({"ok": False, "error": "El campo 'destino' es obligatorio."}), 400

    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO favoritos (destino, datos_form, resumen) VALUES (?, ?, ?)",
            (destino, json.dumps(datos_form, ensure_ascii=False), resumen),
        )
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "error": None})
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al guardar favorito: {str(e)}"}), 500


@app.route("/api/favoritos", methods=["GET"])
def listar_favoritos():
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT id, destino, datos_form, resumen, creado_en FROM favoritos ORDER BY creado_en DESC"
        ).fetchall()
        conn.close()
        resultado = [
            {
                "id": r["id"],
                "destino": r["destino"],
                "datos_form": json.loads(r["datos_form"]) if r["datos_form"] else {},
                "resumen": r["resumen"],
                "creado_en": r["creado_en"],
            }
            for r in rows
        ]
        return jsonify({"favoritos": resultado, "error": None})
    except Exception as e:
        return jsonify({"favoritos": [], "error": str(e)}), 500


@app.route("/api/historial", methods=["GET"])
def listar_historial():
    try:
        conn = get_db()
        rows = conn.execute(
            "SELECT id, destino, fecha_viaje, creado_en FROM historial ORDER BY creado_en DESC LIMIT 10"
        ).fetchall()
        conn.close()
        resultado = [
            {
                "id": r["id"],
                "destino": r["destino"],
                "fecha_viaje": r["fecha_viaje"],
                "creado_en": r["creado_en"],
            }
            for r in rows
        ]
        return jsonify({"historial": resultado, "error": None})
    except Exception as e:
        return jsonify({"historial": [], "error": str(e)}), 500


if __name__ == "__main__":
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key or api_key == "pega-tu-api-key-de-google-ai-studio-aqui":
        print("\n⚠️  ADVERTENCIA: No encontré una GEMINI_API_KEY válida en el archivo .env")
        print("   Obtén tu key gratuita en: https://aistudio.google.com\n")
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port, debug=False)
