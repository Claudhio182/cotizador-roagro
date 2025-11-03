import os
import sqlite3  # Lo dejamos para la inicialización local si es necesario
import datetime
import io
import psycopg2  # <-- CAMBIO: Usamos psycopg2
import psycopg2.extras  # <-- CAMBIO: Para obtener filas como diccionarios
from flask import Flask, render_template, request, send_file
from weasyprint import HTML

# --- Config ---
app = Flask(__name__, static_folder="static", template_folder="templates")

# CAMBIO: La URL de la base de datos se obtiene de las variables de entorno de Render
DATABASE_URL = os.environ.get("DATABASE_URL")
# Si DATABASE_URL no está, usa un archivo local (solo para pruebas)
LOCAL_DATABASE = "cotizaciones.db"

IVA_RATE = 0.19
BASEDIR = os.path.abspath(os.path.dirname(__file__))


# --- DB helpers ---
def get_db():
    """Obtiene una conexión a la base de datos (PostgreSQL o SQLite)"""
    if DATABASE_URL:
        # Conexión a PostgreSQL en la nube
        db = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.DictCursor)
    else:
        # Conexión a SQLite local
        db = sqlite3.connect(LOCAL_DATABASE, check_same_thread=False)
        db.row_factory = sqlite3.Row
    return db


def init_db():
    """Inicializa el esquema de la base de datos"""
    print("Inicializando la base de datos...")
    db = get_db()

    # CAMBIO: Sintaxis de PostgreSQL (SERIAL, NUMERIC)
    # y sintaxis de SQLite (AUTOINCREMENT, REAL)

    is_postgres = hasattr(db, "cursor_factory")  # Una forma de detectar si es postgres

    quotes_table_sql = """
    CREATE TABLE IF NOT EXISTS quotes (
        id {serial_pk},
        folio_number INTEGER UNIQUE NOT NULL,
        client_name TEXT NOT NULL,
        client_address TEXT,
        created_date TEXT NOT NULL,
        subtotal {numeric_type} NOT NULL,
        iva {numeric_type} NOT NULL,
        discount {numeric_type} NOT NULL,
        total {numeric_type} NOT NULL
    )
    """

    items_table_sql = """
    CREATE TABLE IF NOT EXISTS quote_items (
        id {serial_pk},
        quote_id INTEGER NOT NULL,
        description TEXT NOT NULL,
        quantity {numeric_type} NOT NULL,
        unit_price {numeric_type} NOT NULL,
        total {numeric_type} NOT NULL,
        FOREIGN KEY (quote_id) REFERENCES quotes (id)
    )
    """

    if is_postgres:
        pk_type = "SERIAL PRIMARY KEY"
        num_type = "NUMERIC(10, 2)"  # Ej: 10 dígitos, 2 decimales
    else:
        pk_type = "INTEGER PRIMARY KEY AUTOINCREMENT"
        num_type = "REAL"

    with db.cursor() as cur:
        cur.execute(quotes_table_sql.format(serial_pk=pk_type, numeric_type=num_type))
        cur.execute(items_table_sql.format(serial_pk=pk_type, numeric_type=num_type))

    db.commit()
    db.close()
    print("DB inicializada.")


def get_next_folio():
    db = get_db()
    with db.cursor() as cur:
        cur.execute("SELECT MAX(folio_number) FROM quotes")
        max_folio = cur.fetchone()[0]
    db.close()
    return 1001 if max_folio is None else max_folio + 1


# --- Filtro de Formato ---
def format_currency_clp(value):
    try:
        return "{:,.0f}".format(float(value)).replace(",", ".")
    except (ValueError, TypeError):
        return value


app.jinja_env.filters["clp"] = format_currency_clp


# --- Routes ---
@app.route("/")
def index():
    today = datetime.date.today().strftime("%Y-%m-%d")
    return render_template(
        "index.html", next_folio=get_next_folio(), today=today, iva_rate=IVA_RATE
    )


@app.route("/generate_pdf", methods=["POST"])
def generate_pdf():
    f = request.form
    folio = get_next_folio()

    client = {
        "folio_number": folio,
        "date": f.get("quote_date"),
        "client_name": f.get("client_name"),
        "client_address": f.get("client_address"),
        "client_loc": f.get("client_loc"),
        "client_phone": f.get("client_phone"),
        "iva_rate_percent": int(IVA_RATE * 100),
    }

    items = []
    subtotal = 0.0
    descs = f.getlist("item_description[]")
    qtys = f.getlist("item_qty[]")
    prices = f.getlist("item_price[]")

    for i in range(len(descs)):
        if not descs[i]:
            continue
        qty = float(qtys[i] or 0)
        price = float(prices[i] or 0)
        total = qty * price
        items.append(
            {
                "description": descs[i],
                "quantity": qty,
                "unit_price": price,
                "total": total,
            }
        )
        subtotal += total

    discount_percent = float(f.get("discount_percent", 0))
    discount_amount = subtotal * (discount_percent / 100.0)
    base_imponible = subtotal - discount_amount
    iva = base_imponible * IVA_RATE
    total_due = base_imponible + iva

    calc = {
        "subtotal": subtotal,
        "discount": discount_amount,
        "iva": iva,
        "total_due": total_due,
    }

    # CAMBIO: Guardar en DB con psycopg2 (usa %s en lugar de ?)
    db = get_db()
    is_postgres = hasattr(db, "cursor_factory")

    with db.cursor() as cur:
        # CAMBIO: Usamos RETURNING id para obtener el ID en PostgreSQL
        sql_insert_quote = """
        INSERT INTO quotes (folio_number, client_name, client_address, created_date, subtotal, iva, discount, total)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """

        # Agrega RETURNING id si es postgres
        if is_postgres:
            sql_insert_quote += " RETURNING id"

        cur.execute(
            sql_insert_quote,
            (
                folio,
                client["client_name"],
                f"{client['client_address']}, {client['client_loc']}",
                client["date"],
                subtotal,
                iva,
                discount_amount,
                total_due,
            ),
        )

        # CAMBIO: Cómo obtenemos el ID de la fila insertada
        if is_postgres:
            quote_id = cur.fetchone()[0]  # Obtenemos el ID de RETURNING
        else:
            quote_id = cur.lastrowid  # Método de SQLite

        for it in items:
            cur.execute(
                """
                INSERT INTO quote_items (quote_id, description, quantity, unit_price, total)
                VALUES (%s, %s, %s, %s, %s)
            """,
                (
                    quote_id,
                    it["description"],
                    it["quantity"],
                    it["unit_price"],
                    it["total"],
                ),
            )
    db.commit()  # Importante: hacer commit
    db.close()

    html = render_template("quote_template.html", client=client, items=items, calc=calc)
    pdf_bytes = HTML(string=html, base_url=BASEDIR).write_pdf()

    return send_file(
        io.BytesIO(pdf_bytes),
        as_attachment=True,
        download_name=f"cotizacion_folio_{folio}.pdf",
        mimetype="application/pdf",
    )


# CAMBIO: Eliminamos el if __name__ == "__main__"
# Gunicorn (en render.yaml) se encargará de iniciar la app.
# Si quieres probar localmente, ejecuta:
# 1. (Opcional) python -c 'from app import init_db; init_db()'
# 2. gunicorn app:app
