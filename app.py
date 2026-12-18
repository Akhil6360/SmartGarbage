import os
import uuid
import secrets
import smtplib
import ssl
from email.message import EmailMessage
from datetime import datetime, timedelta

import mysql.connector
from flask import (
    Flask, render_template, request, redirect,
    session, flash, url_for
)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash


# ==========================================
# FLASK CONFIGURATION
# ==========================================

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "local-development-secret")

UPLOAD_FOLDER = os.path.join(app.root_path, "static", "uploads")
ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Calibration for the user's 1.5-litre demonstration dustbin
EMPTY_DISTANCE_CM = 14.5
FULL_DISTANCE_CM = 2.0

# The Alerts page displays the latest reading once the bin reaches 20%.
ALERT_START_PERCENTAGE = 20
FULL_PERCENTAGE = 100

TASK_STATUSES = ["Pending", "In Progress", "Completed"]


@app.before_request
def show_requested_page():
    print("REQUEST RECEIVED:", request.path, flush=True)


# ==========================================
# DATABASE CONNECTION AND HELPERS
# ==========================================

def get_db_connection():
    return mysql.connector.connect(
        host=os.environ.get("DB_HOST", "localhost"),
user=os.environ.get("DB_USER", "root"),
password=os.environ.get("DB_PASSWORD", ""),
database=os.environ.get("DB_NAME", "smartgarbage_db"),
port=int(os.environ.get("DB_PORT", "3306"))
    )


def close_db(cursor=None, connection=None):
    if cursor:
        cursor.close()
    if connection and connection.is_connected():
        connection.close()


def calculate_fill_percentage(distance):
    if EMPTY_DISTANCE_CM <= FULL_DISTANCE_CM:
        raise ValueError("Invalid sensor calibration values.")

    percentage = (
        (EMPTY_DISTANCE_CM - distance)
        / (EMPTY_DISTANCE_CM - FULL_DISTANCE_CM)
    ) * 100

    return max(0, min(100, round(percentage)))


def get_bin_status(fill_percentage):
    """Return a readable status for each garbage-fill range."""
    if fill_percentage >= 100:
        return "Full"
    if fill_percentage >= 80:
        return "Almost Full"
    if fill_percentage >= 60:
        return "High"
    if fill_percentage >= 40:
        return "Medium"
    if fill_percentage >= 20:
        return "Low"
    return "Empty"


def get_due_datetime():
    return datetime.now() + timedelta(hours=24)


def parse_deadline(value):
    """Convert datetime-local input into MySQL DATETIME."""
    if not value:
        return None

    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M")
    except ValueError:
        return None


def sync_bin_collection_task(cursor, bin_record):
    bin_id = bin_record["id"]

    cursor.execute("""
        SELECT id
        FROM collections
        WHERE task_type = 'Bin Collection'
          AND source_id = %s
        LIMIT 1
    """, (bin_id,))

    if cursor.fetchone():
        return

    cursor.execute("""
        SELECT id
        FROM collections
        WHERE bin_name = %s
          AND location = %s
          AND (task_type = 'Bin Collection' OR task_type IS NULL)
        LIMIT 1
    """, (bin_record["bin_name"], bin_record["location"]))

    existing = cursor.fetchone()

    if existing:
        cursor.execute("""
            UPDATE collections
            SET task_type = 'Bin Collection',
                source_id = %s,
                due_at = COALESCE(due_at, %s)
            WHERE id = %s
        """, (bin_id, get_due_datetime(), existing["id"]))
    else:
        cursor.execute("""
            INSERT INTO collections
            (
                bin_name, location, collection_status, assigned_to,
                task_type, source_id, task_description, due_at
            )
            VALUES (%s, %s, 'Pending', NULL,
                    'Bin Collection', %s, %s, %s)
        """, (
            bin_record["bin_name"],
            bin_record["location"],
            bin_id,
            bin_record.get("description") or "Regular dustbin collection",
            get_due_datetime()
        ))


def sync_all_bin_tasks(cursor):
    cursor.execute("""
        SELECT id, bin_name, location, description
        FROM bins
        ORDER BY id ASC
    """)

    for bin_record in cursor.fetchall():
        sync_bin_collection_task(cursor, bin_record)


def sync_complaint_status(cursor, complaint_id, task_status):
    if not complaint_id:
        return

    complaint_status = {
        "Pending": "Pending",
        "In Progress": "In Progress",
        "Completed": "Resolved"
    }.get(task_status)

    if complaint_status:
        cursor.execute("""
            UPDATE complaints
            SET status = %s
            WHERE id = %s
        """, (complaint_status, complaint_id))


def update_task_status(cursor, task_id, new_status):
    cursor.execute("""
        SELECT task_type, source_id
        FROM collections
        WHERE id = %s
    """, (task_id,))

    task = cursor.fetchone()

    if not task:
        return False

    cursor.execute("""
        UPDATE collections
        SET collection_status = %s,
            completed_at = CASE
                WHEN %s = 'Completed' THEN CURRENT_TIMESTAMP
                ELSE NULL
            END
        WHERE id = %s
    """, (new_status, new_status, task_id))

    if task["task_type"] == "Citizen Complaint":
        sync_complaint_status(cursor, task["source_id"], new_status)

    return True


def get_latest_readings(cursor):
    cursor.execute("""
        SELECT b.*
        FROM bin_readings b
        INNER JOIN (
            SELECT bin_name, MAX(id) AS latest_id
            FROM bin_readings
            GROUP BY bin_name
        ) latest ON b.id = latest.latest_id
        ORDER BY b.id DESC
    """)

    return cursor.fetchall()


# ==========================================
# HOME PAGE
# ==========================================

@app.route("/")
def home():
    return redirect(url_for("citizen_login"))


# ==========================================
# ADMIN SIGNUP
# ==========================================

@app.route("/signup", methods=["GET", "POST"])
def signup():
    message = ""

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        security_question = request.form.get("security_question", "").strip()
        security_answer = request.form.get("security_answer", "").strip().lower()

        if not name or not email or not password or not security_question or not security_answer:
            message = "Please fill in all fields, including your security question and answer."
            return render_template("signup.html", message=message)

        if len(password) < 8:
            message = "Password must contain at least 8 characters."
            return render_template("signup.html", message=message)

        connection = cursor = None

        try:
            connection = get_db_connection()
            cursor = connection.cursor()

            cursor.execute("""
                INSERT INTO admins (name, email, password, security_question, security_answer_hash)
                VALUES (%s, %s, %s, %s, %s)
            """, (
                name,
                email,
                generate_password_hash(password),
                security_question,
                generate_password_hash(security_answer)
            ))

            connection.commit()
            flash("Admin registration successful. Please login.")
            return redirect(url_for("login"))

        except mysql.connector.IntegrityError:
            message = "Email already registered!"

        except mysql.connector.Error:
            app.logger.exception("ADMIN SIGNUP ERROR")
            message = "Database error. Please try again."

        finally:
            close_db(cursor, connection)

    return render_template("signup.html", message=message)


# ==========================================
# ADMIN LOGIN
# ==========================================

@app.route("/login", methods=["GET", "POST"])
def login():
    session.pop("password_recovery", None)
    message = ""
    wrong_password = False
    entered_email = ""

    if request.method == "POST":
        entered_email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        connection = cursor = None

        try:
            connection = get_db_connection()
            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                "SELECT * FROM admins WHERE email = %s",
                (entered_email,)
            )

            admin = cursor.fetchone()

            if not admin:
                message = "No admin account found with this email address."
            elif check_password_hash(admin["password"], password):
                session.clear()
                session["admin_id"] = admin["id"]
                session["admin_name"] = admin["name"]
                return redirect(url_for("dashboard"))
            else:
                message = "Incorrect password!"
                wrong_password = True

        except mysql.connector.Error:
            app.logger.exception("ADMIN LOGIN ERROR")
            message = "Database connection error."

        finally:
            close_db(cursor, connection)

    return render_template(
        "login.html",
        message=message,
        wrong_password=wrong_password,
        entered_email=entered_email
    )


# ==========================================
# DRIVER SIGNUP
# ==========================================

@app.route("/driver-signup", methods=["GET", "POST"])
def driver_signup():
    message = ""

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        security_question = request.form.get("security_question", "").strip()
        security_answer = request.form.get("security_answer", "").strip().lower()

        if not all([name, email, phone, password, security_question, security_answer]):
            message = "Please fill in all fields."

        elif not phone.isdigit() or len(phone) != 10:
            message = "Enter a valid 10-digit phone number."

        elif len(password) < 8:
            message = "Password must contain at least 8 characters."

        else:
            connection = cursor = None

            try:
                connection = get_db_connection()
                cursor = connection.cursor()

                cursor.execute("""
                    INSERT INTO drivers (name, email, phone, password, security_question, security_answer_hash)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (
                    name,
                    email,
                    phone,
                    generate_password_hash(password),
                    security_question,
                    generate_password_hash(security_answer)
                ))

                connection.commit()
                flash("Driver registration successful. Please login.")

                return redirect(url_for("driver_login"))

            except mysql.connector.IntegrityError:
                message = "This email is already registered."

            except mysql.connector.Error:
                app.logger.exception("DRIVER SIGNUP ERROR")
                message = "Could not register driver. Please try again."

            finally:
                close_db(cursor, connection)

    return render_template("driver_signup.html", message=message)


# ==========================================
# DRIVER LOGIN
# ==========================================

@app.route("/driver-login", methods=["GET", "POST"])
def driver_login():
    session.pop("password_recovery", None)
    message = ""
    wrong_password = False
    entered_email = ""

    if request.method == "POST":
        entered_email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        connection = cursor = None

        try:
            connection = get_db_connection()
            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                "SELECT * FROM drivers WHERE email = %s",
                (entered_email,)
            )

            driver = cursor.fetchone()

            if not driver:
                message = "No driver account found with this email address."
            elif check_password_hash(driver["password"], password):
                session.clear()
                session["driver_id"] = driver["id"]
                session["driver_name"] = driver["name"]
                session["driver_email"] = driver["email"]
                return redirect(url_for("driver_dashboard"))
            else:
                message = "Incorrect password!"
                wrong_password = True

        except mysql.connector.Error:
            app.logger.exception("DRIVER LOGIN ERROR")
            message = "Database connection error."

        finally:
            close_db(cursor, connection)

    return render_template(
        "driver_login.html",
        message=message,
        wrong_password=wrong_password,
        entered_email=entered_email
    )


# ==========================================
# DRIVER DASHBOARD
# ==========================================

@app.route("/driver-dashboard")
def driver_dashboard():
    if "driver_id" not in session:
        return redirect(url_for("driver_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT *
            FROM collections
            WHERE LOWER(TRIM(assigned_to)) = LOWER(TRIM(%s))
               OR LOWER(TRIM(assigned_to)) = LOWER(TRIM(%s))
            ORDER BY
                CASE
                    WHEN collection_status = 'Pending' THEN 1
                    WHEN collection_status = 'In Progress' THEN 2
                    ELSE 3
                END,
                due_at ASC,
                id DESC
        """, (
            session["driver_name"],
            session["driver_email"]
        ))

        tasks = cursor.fetchall()

        current_time = datetime.now()

        total_tasks = len(tasks)

        pending_tasks = sum(
            t["collection_status"] == "Pending" for t in tasks
        )

        ongoing_tasks = sum(
            t["collection_status"] == "In Progress" for t in tasks
        )

        completed_tasks = sum(
            t["collection_status"] == "Completed" for t in tasks
        )

        history = [
            t for t in tasks
            if t["collection_status"] == "Completed"
        ]

        overdue_tasks = [
            t for t in tasks
            if t["collection_status"] != "Completed"
            and t["due_at"] is not None
            and t["due_at"] < current_time
        ]

        overdue_count = len(overdue_tasks)

        return render_template(
            "driver_dashboard.html",
            name=session["driver_name"],
            tasks=tasks,
            history=history,
            total_tasks=total_tasks,
            pending_tasks=pending_tasks,
            ongoing_tasks=ongoing_tasks,
            completed_tasks=completed_tasks,
            overdue_tasks=overdue_tasks,
            overdue_count=overdue_count,
            now=datetime.now
        )

    except mysql.connector.Error:
        app.logger.exception("DRIVER DASHBOARD ERROR")
        return "Could not load driver dashboard. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# DRIVER UPDATE COLLECTION STATUS
# ==========================================

@app.route("/driver-update-collection/<int:collection_id>", methods=["POST"])
def driver_update_collection(collection_id):
    if "driver_id" not in session:
        return redirect(url_for("driver_login"))

    new_status = request.form.get("collection_status", "")

    if new_status not in TASK_STATUSES:
        flash("Invalid collection status.")
        return redirect(url_for("driver_dashboard"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT id
            FROM collections
            WHERE id = %s
              AND (
                LOWER(TRIM(assigned_to)) = LOWER(TRIM(%s))
                OR LOWER(TRIM(assigned_to)) = LOWER(TRIM(%s))
              )
        """, (
            collection_id,
            session["driver_name"],
            session["driver_email"]
        ))

        if not cursor.fetchone():
            flash("Task not found or it is not assigned to you.")
            return redirect(url_for("driver_dashboard"))

        update_task_status(cursor, collection_id, new_status)

        connection.commit()
        flash("Collection task status updated successfully!")

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("DRIVER COLLECTION UPDATE ERROR")
        flash("Could not update collection status.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("driver_dashboard"))


# ==========================================
# DRIVER LOGOUT
# ==========================================

@app.route("/driver-logout")
def driver_logout():
    session.pop("driver_id", None)
    session.pop("driver_name", None)
    session.pop("driver_email", None)

    return redirect(url_for("driver_login"))


# ==========================================
# CITIZEN SIGNUP
# ==========================================

@app.route("/citizen-signup", methods=["GET", "POST"])
def citizen_signup():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        address = request.form.get("address", "").strip()
        security_question = request.form.get("security_question", "").strip()
        security_answer = request.form.get("security_answer", "").strip().lower()

        if not all([name, email, phone, password, address, security_question, security_answer]):
            flash("Please fill in all fields.")
            return redirect(url_for("citizen_signup"))

        if len(password) < 8:
            flash("Password must contain at least 8 characters.")
            return redirect(url_for("citizen_signup"))

        if not phone.isdigit() or len(phone) != 10:
            flash("Please enter a valid 10-digit phone number.")
            return redirect(url_for("citizen_signup"))

        connection = cursor = None

        try:
            connection = get_db_connection()
            cursor = connection.cursor()

            cursor.execute(
                "SELECT id FROM citizens WHERE email = %s",
                (email,)
            )

            if cursor.fetchone():
                flash("Email already registered. Please login.")
                return redirect(url_for("citizen_login"))

            cursor.execute("""
                INSERT INTO citizens (name, email, phone, password, address, security_question, security_answer_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """, (
                name,
                email,
                phone,
                generate_password_hash(password),
                address,
                security_question,
                generate_password_hash(security_answer)
            ))

            connection.commit()
            flash("Registration successful! Please login.")

            return redirect(url_for("citizen_login"))

        except mysql.connector.Error:
            if connection:
                connection.rollback()

            app.logger.exception("CITIZEN SIGNUP ERROR")
            flash("Registration failed. Please try again.")

        finally:
            close_db(cursor, connection)

    return render_template("citizen_signup.html")


# ==========================================
# CITIZEN LOGIN
# ==========================================

@app.route("/citizen-login", methods=["GET", "POST"])
def citizen_login():
    session.pop("password_recovery", None)
    message = ""
    wrong_password = False
    entered_email = ""

    if request.method == "POST":
        entered_email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        connection = cursor = None

        try:
            connection = get_db_connection()
            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                "SELECT * FROM citizens WHERE email = %s",
                (entered_email,)
            )

            citizen = cursor.fetchone()

            if not citizen:
                message = "No citizen account found with this email address."
            elif check_password_hash(citizen["password"], password):
                session.clear()
                session["citizen_id"] = citizen["id"]
                session["citizen_name"] = citizen["name"]
                return redirect(url_for("citizen_dashboard"))
            else:
                message = "Incorrect password!"
                wrong_password = True

        except mysql.connector.Error:
            app.logger.exception("CITIZEN LOGIN ERROR")
            message = "Login failed because of a database error."

        finally:
            close_db(cursor, connection)

    return render_template(
        "citizen_login.html",
        message=message,
        wrong_password=wrong_password,
        entered_email=entered_email
    )


# ==========================================
# CITIZEN DASHBOARD
# ==========================================

@app.route("/citizen-dashboard")
def citizen_dashboard():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    return render_template("citizen_dashboard.html")


# ==========================================
# CITIZEN NOTIFICATIONS
# ==========================================

@app.route("/citizen-notifications")
def citizen_notifications():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                id, category, location, status, admin_remark, created_at,
                CASE
                    WHEN status = 'Resolved' THEN 'Your complaint is solved!'
                    WHEN status = 'In Progress' THEN 'Work has started on your complaint.'
                    ELSE 'Your complaint has been received.'
                END AS notification_title,
                CASE
                    WHEN status = 'Resolved'
                        THEN 'The garbage problem you reported has been successfully resolved.'
                    WHEN status = 'In Progress'
                        THEN 'The admin has started working on the garbage problem you reported.'
                    ELSE 'Your report is waiting for action from the admin.'
                END AS notification_message
            FROM complaints
            WHERE citizen_id = %s
            ORDER BY created_at DESC, id DESC
        """, (session["citizen_id"],))

        notifications = cursor.fetchall()

        return render_template(
            "citizen_notifications.html",
            notifications=notifications
        )

    except Exception:
        app.logger.exception("CITIZEN NOTIFICATIONS ERROR")
        return "Could not load notifications. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# CITIZEN PROFILE
# ==========================================

@app.route("/citizen-profile")
def citizen_profile():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT id, name, email, phone, address, created_at
            FROM citizens
            WHERE id = %s
        """, (session["citizen_id"],))

        citizen = cursor.fetchone()

        if not citizen:
            session.clear()
            flash("Citizen account not found. Please login again.")
            return redirect(url_for("citizen_login"))

        return render_template(
            "citizen_profile.html",
            citizen=citizen
        )

    except Exception:
        app.logger.exception("CITIZEN PROFILE ERROR")
        return "Could not load your profile. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# EDIT CITIZEN PROFILE
# ==========================================

@app.route("/citizen-edit-profile", methods=["GET", "POST"])
def citizen_edit_profile():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        citizen_id = session["citizen_id"]

        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            phone = request.form.get("phone", "").strip()
            address = request.form.get("address", "").strip()

            if not all([name, email, phone, address]):
                flash("Please fill in all fields.")
                return redirect(url_for("citizen_edit_profile"))

            if not phone.isdigit() or len(phone) != 10:
                flash("Please enter a valid 10-digit phone number.")
                return redirect(url_for("citizen_edit_profile"))

            cursor.execute("""
                SELECT id FROM citizens
                WHERE email = %s AND id != %s
            """, (email, citizen_id))

            if cursor.fetchone():
                flash("This email address is already registered.")
                return redirect(url_for("citizen_edit_profile"))

            cursor.execute("""
                UPDATE citizens
                SET name = %s, email = %s, phone = %s, address = %s
                WHERE id = %s
            """, (name, email, phone, address, citizen_id))

            connection.commit()
            session["citizen_name"] = name

            flash("Your profile has been updated successfully!")
            return redirect(url_for("citizen_profile"))

        cursor.execute("""
            SELECT id, name, email, phone, address, created_at
            FROM citizens WHERE id = %s
        """, (citizen_id,))

        citizen = cursor.fetchone()

        if not citizen:
            session.clear()
            flash("Citizen account not found. Please login again.")
            return redirect(url_for("citizen_login"))

        return render_template(
            "citizen_edit_profile.html",
            citizen=citizen
        )

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("EDIT CITIZEN PROFILE ERROR")
        flash("Could not update your profile. Please try again.")

        return redirect(url_for("citizen_profile"))

    finally:
        close_db(cursor, connection)


# ==========================================
# NEARBY SMART BINS - CITIZEN
# ==========================================

@app.route("/citizen-nearby-bins")
def citizen_nearby_bins():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                b.id, b.bin_name, b.location, b.description,
                br.distance, br.fill_percentage,
                COALESCE(br.status, 'No Data') AS status,
                br.created_at AS last_updated
            FROM bins b
            JOIN citizens c ON c.id = %s
            LEFT JOIN (
                SELECT r1.*
                FROM bin_readings r1
                INNER JOIN (
                    SELECT bin_name, location, MAX(id) AS latest_id
                    FROM bin_readings
                    GROUP BY bin_name, location
                ) latest ON r1.id = latest.latest_id
            ) br
                ON LOWER(TRIM(br.bin_name)) = LOWER(TRIM(b.bin_name))
                AND LOWER(TRIM(br.location)) = LOWER(TRIM(b.location))
            WHERE
                LOWER(TRIM(b.location)) = LOWER(TRIM(c.address))
                OR LOWER(TRIM(c.address)) LIKE
                    CONCAT('%', LOWER(TRIM(b.location)), '%')
                OR LOWER(TRIM(b.location)) LIKE
                    CONCAT('%', LOWER(TRIM(c.address)), '%')
            ORDER BY b.id DESC
        """, (session["citizen_id"],))

        bins = cursor.fetchall()

        return render_template(
            "citizen_nearby_bins.html",
            bins=bins
        )

    except Exception:
        app.logger.exception("NEARBY BINS ERROR")
        return "Could not load nearby bins. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# COLLECTION UPDATES - CITIZEN
# ==========================================

@app.route("/citizen-collection-updates")
def citizen_collection_updates():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                id, category, description, location, image_filename,
                CASE WHEN status = 'Resolved' THEN 'Completed'
                     ELSE status END AS status,
                admin_remark, created_at
            FROM complaints
            WHERE citizen_id = %s
            ORDER BY created_at DESC, id DESC
        """, (session["citizen_id"],))

        reports = cursor.fetchall()

        return render_template(
            "citizen_collection_updates.html",
            reports=reports
        )

    except Exception:
        app.logger.exception("CITIZEN COLLECTION UPDATES ERROR")
        return "Could not load your collection updates. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)
# ==========================================
# CITIZEN FEEDBACK & RATING
# ==========================================

@app.route("/citizen-feedback", methods=["GET", "POST"])
def citizen_feedback():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        citizen_id = session["citizen_id"]

        if request.method == "POST":
            complaint_id = request.form.get("complaint_id", type=int)
            rating = request.form.get("rating", type=int)
            feedback = request.form.get("feedback", "").strip()

            if not complaint_id or not rating or rating < 1 or rating > 5:
                flash("Please select a star rating from 1 to 5.")
                return redirect(url_for("citizen_feedback"))

            cursor.execute("""
                UPDATE complaints
                SET rating = %s,
                    feedback = %s,
                    feedback_at = NOW()
                WHERE id = %s
                  AND citizen_id = %s
                  AND status = 'Resolved'
                  AND rating IS NULL
            """, (rating, feedback or None, complaint_id, citizen_id))

            connection.commit()

            if cursor.rowcount > 0:
                flash("Thank you! Your feedback and rating have been submitted.")
            else:
                flash("Feedback could not be saved or was already submitted.")

            return redirect(url_for("citizen_feedback"))

        cursor.execute("""
            SELECT
                id, category, description, location,
                admin_remark, created_at,
                rating, feedback, feedback_at
            FROM complaints
            WHERE citizen_id = %s
              AND status = 'Resolved'
            ORDER BY feedback IS NOT NULL ASC, created_at DESC, id DESC
        """, (citizen_id,))

        resolved_reports = cursor.fetchall()

        return render_template(
            "citizen_feedback.html",
            reports=resolved_reports
        )

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("CITIZEN FEEDBACK ERROR")
        flash("Could not load feedback page. Please try again.")
        return redirect(url_for("citizen_dashboard"))

    finally:
        close_db(cursor, connection)

# ==========================================
# CITIZEN LOGOUT
# ==========================================

@app.route("/citizen-logout")
def citizen_logout():
    session.pop("citizen_id", None)
    session.pop("citizen_name", None)

    return redirect(url_for("citizen_login"))


# ==========================================
# REPORT GARBAGE - CITIZEN
# ==========================================

@app.route("/report-garbage", methods=["GET", "POST"])
def report_garbage():
    if "citizen_id" not in session:
        return redirect(url_for("citizen_login"))

    if request.method == "POST":
        category = request.form.get("category", "").strip()
        description = request.form.get("description", "").strip()
        location = request.form.get("location", "").strip()
        image = request.files.get("image")

        if not category or not description or not location or not image:
            flash("Please complete all fields and upload a photo.")
            return redirect(url_for("report_garbage"))

        if image.filename == "":
            flash("Please select a garbage photo.")
            return redirect(url_for("report_garbage"))

        safe_name = secure_filename(image.filename)
        extension = os.path.splitext(safe_name)[1].lower().lstrip(".")

        if extension not in ALLOWED_EXTENSIONS:
            flash("Only JPG, JPEG, PNG and WEBP images are allowed.")
            return redirect(url_for("report_garbage"))

        filename = str(uuid.uuid4()) + "." + extension
        image_path = os.path.join(UPLOAD_FOLDER, filename)

        connection = cursor = None

        try:
            image.save(image_path)

            connection = get_db_connection()
            cursor = connection.cursor()

            cursor.execute("""
                INSERT INTO complaints
                (citizen_id, category, description, location, image_filename)
                VALUES (%s, %s, %s, %s, %s)
            """, (
                session["citizen_id"], category,
                description, location, filename
            ))

            complaint_id = cursor.lastrowid

            cursor.execute("""
                INSERT INTO collections
                (
                    bin_name, location, collection_status, assigned_to,
                    task_type, source_id, task_description, due_at
                )
                VALUES (%s, %s, 'Pending', NULL,
                        'Citizen Complaint', %s, %s, %s)
            """, (
                "Complaint #" + str(complaint_id),
                location,
                complaint_id,
                category + ": " + description,
                get_due_datetime()
            ))

            connection.commit()

            flash(
                f"Complaint submitted successfully! Your Complaint ID is #{complaint_id}."
            )

            return redirect(url_for("report_garbage"))

        except Exception:
            if connection:
                connection.rollback()

            if os.path.exists(image_path):
                os.remove(image_path)

            app.logger.exception("COMPLAINT SUBMISSION ERROR")
            flash("Could not submit your complaint. Please try again.")

        finally:
            close_db(cursor, connection)

    return render_template("report_garbage.html")


# ==========================================
# ADMIN - CITIZEN REPORTS
# ==========================================

@app.route("/citizen-reports")
def citizen_reports():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                complaints.id, complaints.category,
                complaints.description, complaints.location,
                complaints.image_filename, complaints.status,
                complaints.created_at,
                citizens.name AS citizen_name,
                citizens.email AS citizen_email,
                citizens.phone AS citizen_phone
            FROM complaints
            JOIN citizens ON complaints.citizen_id = citizens.id
            ORDER BY complaints.created_at DESC
        """)

        reports = cursor.fetchall()

        return render_template(
            "citizen_reports.html",
            reports=reports
        )

    except Exception:
        app.logger.exception("CITIZEN REPORTS ERROR")
        flash("Could not load citizen reports.")
        return redirect(url_for("dashboard"))

    finally:
        close_db(cursor, connection)


# ==========================================
# UPDATE CITIZEN COMPLAINT STATUS
# ==========================================

@app.route("/update-complaint/<int:complaint_id>", methods=["POST"])
def update_complaint(complaint_id):
    if "admin_id" not in session:
        return redirect(url_for("login"))

    new_status = request.form.get("status", "")
    allowed_statuses = ["Pending", "In Progress", "Resolved"]

    if new_status not in allowed_statuses:
        flash("Invalid complaint status.")
        return redirect(url_for("citizen_reports"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        cursor.execute("""
            UPDATE complaints SET status = %s WHERE id = %s
        """, (new_status, complaint_id))

        task_status = {
            "Pending": "Pending",
            "In Progress": "In Progress",
            "Resolved": "Completed"
        }[new_status]

        cursor.execute("""
            UPDATE collections
            SET collection_status = %s,
                completed_at = CASE
                    WHEN %s = 'Completed' THEN CURRENT_TIMESTAMP
                    ELSE NULL
                END
            WHERE task_type = 'Citizen Complaint'
              AND source_id = %s
        """, (task_status, task_status, complaint_id))

        connection.commit()
        flash("Complaint status updated successfully!")

    except Exception:
        if connection:
            connection.rollback()

        app.logger.exception("COMPLAINT STATUS UPDATE ERROR")
        flash("Could not update complaint status.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("citizen_reports"))


# ==========================================
# ADMIN DASHBOARD
# ==========================================

@app.route("/dashboard")
def dashboard():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        readings = get_latest_readings(cursor)

        total_bins = len(readings)
        normal_bins = sum(
            r["status"] in ("Empty", "Low", "Medium") for r in readings
        )
        nearly_full_bins = sum(
            r["status"] in ("High", "Almost Full") for r in readings
        )
        full_bins = sum(r["status"] == "Full" for r in readings)

        return render_template(
            "dashboard.html",
            name=session["admin_name"],
            readings=readings,
            total_bins=total_bins,
            normal_bins=normal_bins,
            nearly_full_bins=nearly_full_bins,
            full_bins=full_bins
        )

    except Exception:
        app.logger.exception("ADMIN DASHBOARD ERROR")
        return "Could not load admin dashboard. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# BIN MONITORING
# ==========================================

@app.route("/monitoring")
def monitoring():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        readings = get_latest_readings(cursor)

        return render_template(
            "monitoring.html",
            name=session["admin_name"],
            readings=readings
        )

    finally:
        close_db(cursor, connection)


# ==========================================
# ALERTS PAGE
# ==========================================

@app.route("/alerts")
def alerts():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT b.*
            FROM bin_readings b
            INNER JOIN (
                SELECT bin_name, MAX(id) AS latest_id
                FROM bin_readings
                GROUP BY bin_name
            ) latest ON b.id = latest.latest_id
            WHERE b.fill_percentage >= %s
            ORDER BY b.id DESC
        """, (ALERT_START_PERCENTAGE,))

        alert_readings = cursor.fetchall()

        return render_template(
            "alerts.html",
            name=session["admin_name"],
            alerts=alert_readings
        )

    finally:
        close_db(cursor, connection)


# ==========================================
# COLLECTION MANAGEMENT - ADMIN
# ==========================================

@app.route("/collections")
def collections():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        sync_all_bin_tasks(cursor)
        connection.commit()

        cursor.execute("""
            SELECT *
            FROM collections
            ORDER BY
                CASE
                    WHEN due_at IS NOT NULL
                     AND due_at < NOW()
                     AND collection_status != 'Completed'
                    THEN 0
                    ELSE 1
                END,
                id DESC
        """)

        collection_records = cursor.fetchall()

        cursor.execute("""
            SELECT id, name, email
            FROM drivers
            ORDER BY name ASC
        """)

        driver_records = cursor.fetchall()

        cursor.execute("""
            SELECT *
            FROM collections
            WHERE due_at IS NOT NULL
              AND due_at < NOW()
              AND collection_status != 'Completed'
            ORDER BY due_at ASC
        """)

        overdue_tasks = cursor.fetchall()

        return render_template(
            "collection.html",
            name=session["admin_name"],
            collections=collection_records,
            drivers=driver_records,
            overdue_tasks=overdue_tasks,
            overdue_count=len(overdue_tasks),
            now=datetime.now
        )

    except mysql.connector.Error:
        app.logger.exception("COLLECTION PAGE ERROR")
        return "Could not load collection records. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# UPDATE COLLECTION - ADMIN
# ==========================================

@app.route("/update-collection/<int:collection_id>", methods=["POST"])
def update_collection(collection_id):
    if "admin_id" not in session:
        return redirect(url_for("login"))

    assigned_to = request.form.get("assigned_to", "").strip()
    collection_status = request.form.get("collection_status", "")
    deadline_value = request.form.get("due_at", "").strip()

    if collection_status not in TASK_STATUSES:
        flash("Invalid collection status.")
        return redirect(url_for("collections"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT id, due_at
            FROM collections
            WHERE id = %s
        """, (collection_id,))

        existing_task = cursor.fetchone()

        if not existing_task:
            flash("Collection task not found.")
            return redirect(url_for("collections"))

        if deadline_value:
            deadline = parse_deadline(deadline_value)

            if deadline is None:
                flash("Invalid deadline. Please select a valid date and time.")
                return redirect(url_for("collections"))
        else:
            deadline = existing_task["due_at"] or get_due_datetime()

        if collection_status != "Completed" and deadline <= datetime.now():
            flash("Please select a future deadline for an unfinished task.")
            return redirect(url_for("collections"))

        if assigned_to:
            cursor.execute("""
                SELECT name
                FROM drivers
                WHERE LOWER(email) = LOWER(%s)
                   OR LOWER(name) = LOWER(%s)
                LIMIT 1
            """, (assigned_to, assigned_to))

            driver = cursor.fetchone()

            if driver:
                assigned_to = driver["name"]

        cursor.execute("""
            UPDATE collections
            SET assigned_to = %s,
                collection_status = %s,
                due_at = %s,
                completed_at = CASE
                    WHEN %s = 'Completed' THEN CURRENT_TIMESTAMP
                    ELSE NULL
                END
            WHERE id = %s
        """, (
            assigned_to or None,
            collection_status,
            deadline,
            collection_status,
            collection_id
        ))

        cursor.execute("""
            SELECT task_type, source_id
            FROM collections
            WHERE id = %s
        """, (collection_id,))

        task = cursor.fetchone()

        if task and task["task_type"] == "Citizen Complaint":
            sync_complaint_status(
                cursor,
                task["source_id"],
                collection_status
            )

        connection.commit()

        if assigned_to:
            flash(
                "Task and deadline updated successfully for "
                + assigned_to + "."
            )
        else:
            flash("Task and deadline updated successfully.")

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("ADMIN COLLECTION UPDATE ERROR")
        flash("Could not update collection assignment.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("collections"))


# ==========================================
# ANALYTICS PAGE
# ==========================================

@app.route("/analytics")
def analytics():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("SELECT COUNT(*) AS total_bins FROM bins")
        total_bins = cursor.fetchone()["total_bins"]

        cursor.execute("""
            SELECT br.status, br.fill_percentage
            FROM bin_readings br
            INNER JOIN (
                SELECT bin_name, MAX(id) AS latest_id
                FROM bin_readings
                GROUP BY bin_name
            ) latest ON br.id = latest.latest_id
        """)

        readings = cursor.fetchall()

        normal_bins = sum(
            r["status"] in ("Empty", "Low", "Medium") for r in readings
        )
        nearly_full_bins = sum(
            r["status"] in ("High", "Almost Full") for r in readings
        )
        full_bins = sum(r["status"] == "Full" for r in readings)

        average_fill = (
            round(
                sum(float(r["fill_percentage"] or 0) for r in readings)
                / len(readings), 1
            ) if readings else 0
        )

        cursor.execute("""
            SELECT
                COUNT(*) AS total_collections,
                SUM(CASE WHEN collection_status = 'Pending' THEN 1 ELSE 0 END)
                    AS pending_collections,
                SUM(CASE WHEN collection_status = 'In Progress' THEN 1 ELSE 0 END)
                    AS ongoing_collections,
                SUM(CASE WHEN collection_status = 'Completed' THEN 1 ELSE 0 END)
                    AS completed_collections
            FROM collections
        """)

        stats = cursor.fetchone()

        return render_template(
            "analytics.html",
            name=session.get("admin_name", "Admin"),
            total_bins=total_bins,
            normal_bins=normal_bins,
            nearly_full_bins=nearly_full_bins,
            full_bins=full_bins,
            average_fill=average_fill,
            total_collections=stats["total_collections"] or 0,
            pending_collections=stats["pending_collections"] or 0,
            in_progress_collections=stats["ongoing_collections"] or 0,
            completed_collections=stats["completed_collections"] or 0
        )

    except Exception as e:
        app.logger.exception("ANALYTICS ERROR")
        return f"Analytics error: {e}", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# MANAGE BINS
# ==========================================

@app.route("/manage-bins")
def manage_bins():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("SELECT * FROM bins ORDER BY id DESC")
        bin_records = cursor.fetchall()

        return render_template(
            "manage_bins.html",
            name=session.get("admin_name", "Admin"),
            bins=bin_records
        )

    except Exception:
        app.logger.exception("MANAGE BINS ERROR")
        return "Could not load Manage Bins. Check the Flask terminal.", 500

    finally:
        close_db(cursor, connection)


# ==========================================
# ADD BIN
# ==========================================

@app.route("/add-bin", methods=["POST"])
def add_bin():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    bin_name = request.form.get("bin_name", "").strip()
    location = request.form.get("location", "").strip()
    description = request.form.get("description", "").strip()

    if not bin_name or not location:
        flash("Bin name and location are required.")
        return redirect(url_for("manage_bins"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            INSERT INTO bins (bin_name, location, description)
            VALUES (%s, %s, %s)
        """, (bin_name, location, description))

        bin_id = cursor.lastrowid

        sync_bin_collection_task(cursor, {
            "id": bin_id,
            "bin_name": bin_name,
            "location": location,
            "description": description
        })

        connection.commit()
        flash("New bin added and its collection task was created.")

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("ADD BIN ERROR")
        flash("Could not add the bin.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("manage_bins"))


# ==========================================
# EDIT BIN
# ==========================================

@app.route("/edit-bin/<int:bin_id>", methods=["POST"])
def edit_bin(bin_id):
    if "admin_id" not in session:
        return redirect(url_for("login"))

    bin_name = request.form.get("bin_name", "").strip()
    location = request.form.get("location", "").strip()
    description = request.form.get("description", "").strip()

    if not bin_name or not location:
        flash("Bin name and location are required.")
        return redirect(url_for("manage_bins"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            UPDATE bins
            SET bin_name = %s, location = %s, description = %s
            WHERE id = %s
        """, (bin_name, location, description, bin_id))

        cursor.execute("""
            UPDATE collections
            SET bin_name = %s,
                location = %s,
                task_description = %s
            WHERE task_type = 'Bin Collection'
              AND source_id = %s
              AND collection_status != 'Completed'
        """, (bin_name, location, description, bin_id))

        connection.commit()
        flash("Bin details updated successfully.")

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("EDIT BIN ERROR")
        flash("Could not update bin details.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("manage_bins"))


# ==========================================
# DELETE BIN
# ==========================================

@app.route("/delete-bin/<int:bin_id>", methods=["POST"])
def delete_bin(bin_id):
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        cursor.execute(
            "DELETE FROM bins WHERE id = %s",
            (bin_id,)
        )

        connection.commit()
        flash("Bin deleted. Existing collection history has been preserved.")

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("DELETE BIN ERROR")
        flash("Could not delete the bin.")

    finally:
        close_db(cursor, connection)

    return redirect(url_for("manage_bins"))


# ==========================================
# TEST DATABASE INSERTION
# ==========================================

@app.route("/test-database")
def test_database():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        test_distance = 8.25
        test_percentage = calculate_fill_percentage(test_distance)
        test_status = get_bin_status(test_percentage)

        cursor.execute("""
            INSERT INTO bin_readings
            (bin_name, location, distance, fill_percentage, status)
            VALUES (%s, %s, %s, %s, %s)
        """, (
            "Bin 001", "Main Gate", test_distance,
            test_percentage, test_status
        ))

        connection.commit()

        return "Test bin reading saved successfully!"

    finally:
        close_db(cursor, connection)


# ==========================================
# RECEIVE SENSOR DATA FROM ESP32
# ==========================================

@app.route("/api/sensor", methods=["POST"])
def receive_sensor_data():
    data = request.get_json(silent=True)

    if not data or "distance" not in data:
        return {"error": "No valid sensor data received"}, 400

    try:
        distance = float(data["distance"])

        if not 0 <= distance <= 400:
            return {"error": "Distance must be between 0 and 400 cm"}, 400

        fill_percentage = calculate_fill_percentage(distance)
        status = get_bin_status(fill_percentage)

    except (ValueError, TypeError):
        return {"error": "Distance must be a valid number"}, 400

    bin_name = str(data.get("bin_name", "Bin 001")).strip()
    location = str(data.get("location", "Main Gate")).strip()

    if not bin_name:
        bin_name = "Bin 001"

    if not location:
        location = "Main Gate"

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute("""
            SELECT status
            FROM bin_readings
            WHERE bin_name = %s AND location = %s
            ORDER BY id DESC
            LIMIT 1
        """, (bin_name, location))

        previous_reading = cursor.fetchone()
        previous_status = (
            previous_reading["status"] if previous_reading else None
        )

        cursor.execute("""
            INSERT INTO bin_readings
            (bin_name, location, distance, fill_percentage, status)
            VALUES (%s, %s, %s, %s, %s)
        """, (bin_name, location, distance, fill_percentage, status))

        if status == "Full" and previous_status != "Full":

            cursor.execute("""
                SELECT id
                FROM bins
                WHERE LOWER(TRIM(bin_name)) = LOWER(TRIM(%s))
                  AND LOWER(TRIM(location)) = LOWER(TRIM(%s))
                LIMIT 1
            """, (bin_name, location))

            bin_record = cursor.fetchone()
            bin_id = bin_record["id"] if bin_record else None

            if bin_id:
                cursor.execute("""
                    SELECT id
                    FROM collections
                    WHERE task_type = 'Full Bin'
                      AND source_id = %s
                      AND collection_status != 'Completed'
                    LIMIT 1
                """, (bin_id,))
                existing_full_task = cursor.fetchone()
            else:
                cursor.execute("""
                    SELECT id
                    FROM collections
                    WHERE task_type = 'Full Bin'
                      AND bin_name = %s
                      AND location = %s
                      AND collection_status != 'Completed'
                    LIMIT 1
                """, (bin_name, location))
                existing_full_task = cursor.fetchone()

            if not existing_full_task:
                cursor.execute("""
                    INSERT INTO collections
                    (
                        bin_name, location, collection_status, assigned_to,
                        task_type, source_id, task_description, due_at
                    )
                    VALUES (%s, %s, 'Pending', NULL,
                            'Full Bin', %s, %s, %s)
                """, (
                    bin_name,
                    location,
                    bin_id,
                    "Sensor detected that the dustbin is full.",
                    get_due_datetime()
                ))

        connection.commit()

        print(
            f"Sensor distance: {distance} cm | "
            f"Fill: {fill_percentage}% | Status: {status}",
            flush=True
        )

        return {
            "message": "Sensor reading saved successfully",
            "distance": distance,
            "fill_percentage": fill_percentage,
            "status": status
        }, 200

    except mysql.connector.Error:
        if connection:
            connection.rollback()

        app.logger.exception("SENSOR DATABASE ERROR")
        return {"error": "Could not save sensor reading"}, 500

    finally:
        close_db(cursor, connection)


# ==========================================
# VIEW LATEST READINGS
# ==========================================

@app.route("/view-readings")
def view_readings():
    if "admin_id" not in session:
        return redirect(url_for("login"))

    connection = cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        readings = get_latest_readings(cursor)

        return {"readings": readings}

    finally:
        close_db(cursor, connection)


# ==========================================
# TEST ESP32 CONNECTION
# ==========================================

@app.route("/api/test")
def test_connection():
    return {
        "message": "ESP32 connected to Smart Garbage Flask server!",
        "status": "success"
    }, 200


# ==========================================
# ADMIN LOGOUT
# ==========================================

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ==========================================
# FORGOT PASSWORD - ADMIN, DRIVER AND CITIZEN
# ==========================================

RECOVERY_TABLES = {
    "admin": ("admins", "login"),
    "driver": ("drivers", "driver_login"),
    "citizen": ("citizens", "citizen_login")
}

SECURITY_QUESTIONS = [
    "What is your favorite city?",
    "What was the name of your first school?",
    "What is your favorite food?",
    "What is the name of your childhood friend?"
]


def send_recovery_email(to_email, account_type, otp):
    """Send a password-reset OTP using Gmail SMTP over SSL."""
    smtp_email = os.environ.get("SMTP_EMAIL", "").strip()
    smtp_password = os.environ.get("SMTP_APP_PASSWORD", "").strip().replace(" ", "")

    # Always log OTP in terminal for local testing/debugging
    print(f"[{account_type.upper()} OTP for {to_email}]: {otp}", flush=True)

    if not smtp_email or not smtp_password:
        raise RuntimeError(
            "SMTP_EMAIL or SMTP_APP_PASSWORD is missing."
        )

    message = EmailMessage()
    message["Subject"] = f"Smart Garbage ({account_type.capitalize()}) - Password Reset OTP"
    message["From"] = smtp_email
    message["To"] = to_email
    message.set_content(
        f"Hello,\n\n"
        f"Your Smart Garbage ({account_type.capitalize()} Portal) password reset OTP is: {otp}\n\n"
        "This code expires in 10 minutes.\n"
        "If you did not request this email, ignore this email."
    )

    context = ssl.create_default_context()

    with smtplib.SMTP_SSL(
        "smtp.gmail.com",
        465,
        context=context,
        timeout=30
    ) as server:
        server.login(smtp_email, smtp_password)
        server.send_message(message)

    print(f"PASSWORD RESET EMAIL SENT TO {to_email}", flush=True)


@app.route("/forgot-password/<account_type>", methods=["GET", "POST"])
def forgot_password(account_type):
    if account_type not in RECOVERY_TABLES:
        return "Invalid account type.", 404

    table_name, login_endpoint = RECOVERY_TABLES[account_type]
    message = ""
    prefill_email = request.args.get("email", "").strip().lower()
    recovery = session.get("password_recovery", {})

    if request.method == "GET":
        if recovery.get("account_type") != account_type:
            session.pop("password_recovery", None)
            recovery = {}
        return render_template(
            "forgot_password.html",
            account_type=account_type,
            message=message,
            prefill_email=prefill_email,
            security_questions=SECURITY_QUESTIONS,
            recovery=recovery
        )

    action = request.form.get("action", "start")

    if action == "start":
        email = request.form.get("email", "").strip().lower()
        method = request.form.get("method", "email_otp")

        if method not in ("security_question", "email_otp") or not email:
            return render_template(
                "forgot_password.html",
                account_type=account_type,
                message="Enter your registered email and choose a recovery method.",
                prefill_email=email,
                security_questions=SECURITY_QUESTIONS,
                recovery={}
            )

        connection = cursor = None
        try:
            connection = get_db_connection()
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                f"SELECT id, email, security_question, security_answer_hash "
                f"FROM {table_name} WHERE email = %s LIMIT 1",
                (email,)
            )
            account = cursor.fetchone()

            if not account:
                return render_template(
                    "forgot_password.html",
                    account_type=account_type,
                    message=f"No {account_type} account found with that email address.",
                    prefill_email=email,
                    security_questions=SECURITY_QUESTIONS,
                    recovery={}
                )

            if method == "security_question":
                if not account.get("security_question") or not account.get("security_answer_hash"):
                    return render_template(
                        "forgot_password.html",
                        account_type=account_type,
                        message="Security question is not configured for this account. Please use Email OTP instead.",
                        prefill_email=email,
                        security_questions=SECURITY_QUESTIONS,
                        recovery={}
                    )

                session["password_recovery"] = {
                    "account_type": account_type,
                    "account_id": account["id"],
                    "method": method,
                    "email": email,
                    "question": account["security_question"],
                    "verified": False
                }
                return render_template(
                    "forgot_password.html",
                    account_type=account_type,
                    message="",
                    prefill_email=email,
                    security_questions=SECURITY_QUESTIONS,
                    recovery=session["password_recovery"]
                )

            # Method: email_otp
            otp = str(secrets.randbelow(900000) + 100000)
            otp_hash = generate_password_hash(otp)
            expiry = datetime.now() + timedelta(minutes=10)

            cursor.execute(
                f"UPDATE {table_name} SET reset_otp_hash = %s, otp_expiry = %s WHERE id = %s",
                (otp_hash, expiry, account["id"])
            )
            connection.commit()

            try:
                send_recovery_email(email, account_type, otp)
                status_msg = f"A 6-digit OTP has been sent to {email}."
            except Exception as mail_err:
                app.logger.exception("PASSWORD RESET EMAIL ERROR")
                status_msg = f"Email server error ({mail_err}). Check your Flask terminal for the OTP."

            session["password_recovery"] = {
                "account_type": account_type,
                "account_id": account["id"],
                "method": method,
                "email": email,
                "verified": False
            }
            return render_template(
                "forgot_password.html",
                account_type=account_type,
                message=status_msg,
                prefill_email=email,
                security_questions=SECURITY_QUESTIONS,
                recovery=session["password_recovery"]
            )

        except mysql.connector.Error as db_err:
            app.logger.exception("FORGOT PASSWORD START ERROR")
            return render_template(
                "forgot_password.html",
                account_type=account_type,
                message=f"Database error: {db_err.msg}",
                prefill_email=email,
                security_questions=SECURITY_QUESTIONS,
                recovery={}
            )
        finally:
            close_db(cursor, connection)

    recovery = session.get("password_recovery", {})
    if recovery.get("account_type") != account_type:
        session.pop("password_recovery", None)
        return redirect(url_for("forgot_password", account_type=account_type))

    if action == "verify":
        if recovery.get("method") == "security_question":
            answer = request.form.get("security_answer", "").strip().lower()
            connection = cursor = None
            try:
                connection = get_db_connection()
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    f"SELECT security_answer_hash FROM {table_name} WHERE id = %s",
                    (recovery["account_id"],)
                )
                row = cursor.fetchone()
                if row and row.get("security_answer_hash") and check_password_hash(
                    row["security_answer_hash"], answer
                ):
                    recovery["verified"] = True
                    session["password_recovery"] = recovery
                    message = "Security answer verified. Enter your new password."
                else:
                    message = "Incorrect security answer."
            except mysql.connector.Error:
                app.logger.exception("SECURITY ANSWER CHECK ERROR")
                message = "Could not verify the answer. Please try again."
            finally:
                close_db(cursor, connection)

        elif recovery.get("method") == "email_otp":
            otp = request.form.get("otp", "").strip()
            connection = cursor = None
            try:
                connection = get_db_connection()
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    f"SELECT reset_otp_hash, otp_expiry FROM {table_name} WHERE id = %s",
                    (recovery["account_id"],)
                )
                row = cursor.fetchone()
                if (
                    row and row.get("reset_otp_hash") and row.get("otp_expiry")
                    and row["otp_expiry"] >= datetime.now()
                    and otp.isdigit() and len(otp) == 6
                    and check_password_hash(row["reset_otp_hash"], otp)
                ):
                    recovery["verified"] = True
                    session["password_recovery"] = recovery
                    message = "OTP verified. Enter your new password."
                else:
                    message = "Invalid or expired OTP. Request a new code if needed."
            except mysql.connector.Error:
                app.logger.exception("OTP CHECK ERROR")
                message = "Could not verify OTP. Please try again."
            finally:
                close_db(cursor, connection)
        else:
            message = "Invalid recovery session."

        return render_template(
            "forgot_password.html",
            account_type=account_type,
            message=message,
            prefill_email=recovery.get("email", ""),
            security_questions=SECURITY_QUESTIONS,
            recovery=session.get("password_recovery", recovery)
        )

    if action == "reset":
        if not recovery.get("verified"):
            return redirect(url_for("forgot_password", account_type=account_type))

        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if len(new_password) < 8:
            message = "Password must contain at least 8 characters."
        elif new_password != confirm_password:
            message = "Passwords do not match."
        else:
            connection = cursor = None
            try:
                connection = get_db_connection()
                cursor = connection.cursor()
                cursor.execute(
                    f"""UPDATE {table_name}
                        SET password = %s, reset_otp_hash = NULL, otp_expiry = NULL
                        WHERE id = %s""",
                    (generate_password_hash(new_password), recovery["account_id"])
                )
                connection.commit()
                session.pop("password_recovery", None)
                flash("Password reset successful. Please login.")
                return redirect(url_for(login_endpoint))
            except mysql.connector.Error:
                if connection:
                    connection.rollback()
                app.logger.exception("PASSWORD RESET SAVE ERROR")
                message = "Could not reset password. Please try again."
            finally:
                close_db(cursor, connection)

        return render_template(
            "forgot_password.html",
            account_type=account_type,
            message=message,
            prefill_email=recovery.get("email", ""),
            security_questions=SECURITY_QUESTIONS,
            recovery=recovery
        )

    return redirect(url_for("forgot_password", account_type=account_type))


@app.route("/cancel-password-recovery/<account_type>")
def cancel_password_recovery(account_type):
    session.pop("password_recovery", None)
    if account_type not in RECOVERY_TABLES:
        return redirect(url_for("home"))
    return redirect(url_for("forgot_password", account_type=account_type))


# ==========================================
# RUN APPLICATION
# ==========================================

if __name__ == "__main__":
    print("SMART GARBAGE APP STARTED")
    print(app.url_map)

    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False,
        use_reloader=False
    )
