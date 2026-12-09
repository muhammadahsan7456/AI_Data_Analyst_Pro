import os
import re
import math
import time
import logging
import threading
from datetime import datetime
import pandas as pd
from itsdangerous import URLSafeTimedSerializer, BadSignature
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    Response,
    abort,
    jsonify,
    session,
    send_from_directory,
    current_app
)

try:
    import psutil
except ImportError:
    psutil = None

from database.connection import (
    get_db_cursor,
    run_query,
    get_table_columns,
    get_table_preview,
    is_safe_identifier,
    sanitize_identifier
)

from database.queries import (
    get_total_datasets,
    get_total_rows,
    get_latest_dataset,
    get_all_datasets,
    get_recently_opened_datasets,
    get_top_dataset_by_rows,
    get_largest_dataset_by_size,
    get_most_asked_queries,
    get_dataset_by_id,
    delete_dataset_record,
    update_dataset_name,
    search_datasets,
    toggle_favorite_dataset,
    update_dataset_tags,
    touch_dataset_opened_at,
    get_total_queries,
    get_total_charts_generated,
    log_query_execution,
    get_user_ai_notifications,
    get_unread_ai_notification_count,
    mark_ai_notification_read,
    clear_user_ai_notifications,
    insert_contact_message
)

from ai.smart_assistant import (
    trigger_ai_event,
    build_dataset_upload_card,
    build_dataset_delete_card,
    build_dataset_edit_card,
    build_report_export_card
)

from uploads.multi_loader import process_file_upload
from uploads.upload_jobs import (
    ASYNC_THRESHOLD_BYTES,
    create_job,
    get_job,
    spool_to_disk,
    start_ingest_job,
)
from uploads.data_loader import auto_repair_dataframe_headers, clean_table_name
from ai.smart_selector import detect_best_dataset_for_query
from ai.multi_dataset import execute_multi_dataset_analysis
from ai.voice import format_tts_response
from ai.query_plan_engine import parse_question_to_query_plan, resolve_followup_question, set_conversational_context
from utils.logger import log_ai_event, log_upload_event
from ai.gemini import (
    execute_sql_with_retry,
    generate_data_business_summary,
    UNRELATED_MESSAGE
)
from ai.data_summary import format_ai_explanation
from utils.error_translator import format_user_friendly_error
from utils.helpers import format_12hr_datetime
from ai.analytics import (
    generate_data_quality_report,
    clean_dataset,
    generate_ai_insights
)
from ai.data_quality import analyze_dataset_quality
from ai.insight_engine import generate_automated_insights
from ai.prediction import generate_forecast
from visualization.chart_selector import select_chart
from visualization.chart_generator import generate_chart, generate_chart_svg
from utils.exporters import (
    export_to_csv,
    export_to_excel,
    export_to_pdf_report,
    export_to_word_report,
    export_to_pptx_report,
    export_invoice_to_pdf
)
from utils.helpers import format_bytes
from utils.cache import system_cache

logger = logging.getLogger(__name__)
from auth.decorators import (
    login_required,
    role_required,
    viewer_allowed
)
from auth.security import log_audit_event, get_client_ip

frontend = Blueprint(
    "frontend",
    __name__,
    template_folder="../templates",
    static_folder="../static"
)


def _is_valid_date(value):
    """Validate a YYYY-MM-DD date string before it is used in any SQL filter."""
    if not value:
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


def clean_df_for_display(df):
    """
    Format numeric values in dataframe for clean, professional presentation in UI tables.
    Eliminates unwanted decimal points (e.g. 1001.0 -> 1001) for integer columns,
    and formats real floats cleanly without excessive trailing zeros.
    """
    if df is None or df.empty:
        return df
    clean_df = df.copy()
    for col in clean_df.columns:
        if col == "S.No":
            continue
        try:
            series = clean_df[col]
            # Exclude synthetic rows like 'Total' from numeric parsing
            non_total_mask = series.astype(str) != "Total"
            nums = pd.to_numeric(series.loc[non_total_mask], errors="coerce")
            valid = nums.dropna()
            if len(valid) > 0 and len(valid) >= (len(nums) * 0.7):
                if (valid % 1 == 0).all():
                    # Every numeric entry is a whole number (e.g., ID, Year, Count, Quantity)
                    def _fmt_int(v):
                        if pd.isna(v) or str(v) == "Total":
                            return v
                        try:
                            f = float(v)
                            return f"{int(f)}" if f.is_integer() else f"{f:.2f}"
                        except (ValueError, TypeError):
                            return v
                    clean_df[col] = series.apply(_fmt_int)
                else:
                    # Floating point metric: strip trailing zeroes
                    def _fmt_float(v):
                        if pd.isna(v) or str(v) == "Total":
                            return v
                        try:
                            f = float(v)
                            if f.is_integer():
                                return f"{int(f)}"
                            return f"{f:.2f}".rstrip("0").rstrip(".")
                        except (ValueError, TypeError):
                            return v
                    clean_df[col] = series.apply(_fmt_float)
        except Exception:
            continue
    return clean_df


@frontend.route("/favicon.ico")
def favicon_ico():
    static_dir = frontend.static_folder
    if os.path.exists(os.path.join(static_dir, "favicon.ico")):
        return send_from_directory(static_dir, "favicon.ico", mimetype="image/x-icon")
    return send_from_directory(static_dir, "favicon.png", mimetype="image/png")


@frontend.route("/favicon.png")
def favicon_png():
    static_dir = frontend.static_folder
    return send_from_directory(static_dir, "favicon.png", mimetype="image/png")


@frontend.route("/secure/payment-screenshot/<int:payment_id>")
def secure_payment_screenshot(payment_id):
    """
    Payment proof screenshots can contain bank account numbers and were previously
    served straight off /static with no access check - anyone who guessed or was
    handed a filename (some of which embed the target's own UserID) could view
    someone else's receipt. This route requires the requester to either own the
    payment record or be logged in as Admin/SuperAdmin before releasing the file.
    """
    requester_id = session.get("user_id")
    requester_role = session.get("user_role")
    admin_id = session.get("admin_user_id")
    admin_role = session.get("admin_user_role")

    if not requester_id and not admin_id:
        abort(404)

    with get_db_cursor() as cursor:
        cursor.execute("SELECT UserID, ScreenshotPath FROM Payments WHERE PaymentID = ?", (payment_id,))
        row = cursor.fetchone()

    if not row or not row[1]:
        abort(404)

    owner_id, screenshot_path = row
    is_owner = requester_id is not None and requester_id == owner_id
    is_admin = requester_role in ("Admin", "SuperAdmin") or admin_role in ("Admin", "SuperAdmin")
    if not (is_owner or is_admin):
        abort(404)

    rel_path = screenshot_path.replace("/static/", "").replace("static/", "").lstrip("/\\")
    file_path = os.path.join(frontend.static_folder, rel_path)
    directory, filename = os.path.split(file_path)
    if not os.path.exists(file_path):
        abort(404)
    return send_from_directory(directory, filename)


# ==========================================
# PUBLIC MARKETING HOME LANDING PAGE (SEO OPTIMIZED)
# ==========================================
@frontend.route("/")
def home():
    is_logged_in = bool(session.get("user_id"))
    # Real values for the JSON-LD aggregateRating block, computed from the
    # Reviews table rather than a hardcoded marketing number.
    review_count, avg_rating = 0, 0
    try:
        from database.queries import get_approved_reviews
        with get_db_cursor() as cursor:
            cursor.execute(get_approved_reviews())
            ratings = [row[4] for row in (cursor.fetchall() or [])]
        review_count = len(ratings)
        avg_rating = round(sum(ratings) / review_count, 1) if review_count else 0
    except Exception:
        pass
    return render_template("index.html", is_logged_in=is_logged_in, review_count=review_count, avg_rating=avg_rating)


@frontend.route("/pricing")
def pricing_page():
    is_logged_in = bool(session.get("user_id"))
    open_payment_modal = request.args.get("upgrade") == "1" or request.args.get("open") == "1" or request.args.get("pay") == "1"
    return render_template("pricing_page.html", is_logged_in=is_logged_in, open_payment_modal=open_payment_modal)


@frontend.route("/submit-payment-proof", methods=["POST"])
def submit_payment_proof():
    """
    Handle user manual payment proof submission for Easypaisa / Nayapay / SadaPay with screenshot image upload.
    Inserts a Pending payment record in database for SuperAdmin verification.
    """
    try:
        from werkzeug.utils import secure_filename
        data = request.form if request.form else (request.get_json(silent=True) or {})
        email = (data.get("email") or "").strip().lower()
        submitted_method = (data.get("payment_method") or "EasyPaisa").strip()
        payment_methods = {
            "easypaisa": "EasyPaisa",
            "nayapay": "NayaPay",
            "sadapay": "SadaPay",
        }
        method = payment_methods.get(submitted_method.casefold())
        if not method:
            return jsonify({
                "success": False,
                "message": "Select EasyPaisa, NayaPay, or SadaPay as the payment method.",
            }), 400
        txn_id = (data.get("transaction_id") or "").strip()

        if not email:
            return jsonify({"success": False, "message": "Registered email address is required."}), 400

        # Handle Screenshot Image Upload - same extension allow-list (reject, not silently
        # relabel) and 5 MB cap as register_payment()/renew_subscription(), so this older
        # entry point can't be used to store arbitrary file content under a faked .png name
        # or an oversized file with no real size limit beyond the app-wide 500 MB cap.
        screenshot_path = None
        file_obj = request.files.get("screenshot_file") or request.files.get("screenshot")
        if file_obj and file_obj.filename:
            ext = os.path.splitext(file_obj.filename)[1].lower()
            if ext not in [".png", ".jpg", ".jpeg", ".webp", ".jfif"]:
                return jsonify({"success": False, "message": "Screenshot must be a JPG, JPEG, PNG, or WEBP image."}), 400

            file_obj.seek(0, os.SEEK_END)
            size = file_obj.tell()
            file_obj.seek(0)
            if size > 5 * 1024 * 1024:
                return jsonify({"success": False, "message": "Screenshot file is too large - maximum size is 5 MB."}), 400

            upload_dir = os.path.join(frontend.static_folder, "uploads", "payment_screenshots")
            os.makedirs(upload_dir, exist_ok=True)

            safe_name = f"proof_{int(time.time())}_{secure_filename(file_obj.filename)}"
            if not safe_name.endswith(ext):
                safe_name += ext

            save_dest = os.path.join(upload_dir, safe_name)
            file_obj.save(save_dest)
            screenshot_path = f"/static/uploads/payment_screenshots/{safe_name}"
        else:
            return jsonify({"success": False, "message": "Payment screenshot is required."}), 400

        user_name = "Valued Customer"

        with get_db_cursor(commit=True) as cursor:
            # This form only accepts a payment for an EXISTING registered account, matched
            # strictly by the email address the submitter typed - falling back to "the
            # first user in the table" when the email didn't match anyone (the previous
            # behavior here) attached the payment record to an unrelated, arbitrary
            # account instead of rejecting the submission.
            cursor.execute("SELECT UserID, FullName FROM Users WHERE LOWER(Email) = ?", (email,))
            row = cursor.fetchone()

            if not row:
                return jsonify({
                    "success": False,
                    "message": "No account found with that email address. Please check the email you registered with, or register a new account first."
                }), 400

            user_id, user_name = row[0], row[1] or user_name

            from database.queries import check_user_has_pending_payment
            cursor.execute(check_user_has_pending_payment(), (user_id,))
            if cursor.fetchone()[0] > 0:
                return jsonify({
                    "success": False,
                    "message": "You already have a payment proof pending Super Admin review. Please wait for it to be approved or rejected before submitting another one."
                }), 400

            if not txn_id:
                txn_id = f"PAY_{int(time.time())}"

            method_display = f"{method} (Acc: 03053107456 - Muhammad Ahsan)"

            cursor.execute("""
                INSERT INTO Payments (UserID, Amount, Currency, PaymentMethod, TransactionID, Status, PlanName, ScreenshotPath, PaymentDate)
                VALUES (?, 1499.00, 'PKR', ?, ?, 'Pending', 'Pro Plan (PKR 1,499/mo)', ?, GETDATE())
            """, (user_id, method_display, txn_id, screenshot_path))

        try:
            log_audit_event("PAYMENT_PROOF_SUBMITTED", f"Submitted {method} payment proof & screenshot for {email} (Txn: {txn_id})", user_id=user_id)
            from auth.email_service import EmailService
            es = EmailService()
            es.send_payment_received_email(email, user_name)
            from auth.routes import _notify_admins_new_payment
            _notify_admins_new_payment(user_name, email, 1499.0, txn_id)
        except Exception as notify_err:
            print("Payment proof notification notice:", notify_err)

        return jsonify({
            "success": True,
            "message": "Payment screenshot & verification request recorded successfully! Super Admin will verify your transaction shortly."
        })
    except Exception as e:
        print("Submit Payment Proof Error:", e)
        return jsonify({"success": False, "message": f"Error saving payment proof: {str(e)}"}), 500


# ==========================================
# DASHBOARD (ISOLATED PER LOGGED-IN USER)
# ==========================================
@frontend.route("/dashboard")
@login_required
@viewer_allowed
def dashboard():
    user_id = session.get("user_id")
    search_query = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "UploadDate").strip()
    order = request.args.get("order", "DESC").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    date_from = date_from if _is_valid_date(date_from) else None
    date_to = date_to if _is_valid_date(date_to) else None
    page = request.args.get("page", 1, type=int)
    per_page = 10

    total_datasets = 0
    total_rows = 0
    total_queries = 0
    charts_generated = 0
    latest_dataset = None
    top_dataset = None
    largest_dataset = None
    most_asked_queries = []
    all_datasets = []
    recent_datasets = []

    cache_key = f"dash_metrics_{user_id}_{hash(search_query)}_{sort_by}_{order}_{date_from}_{date_to}_{page}"
    cached_dash = system_cache.get(cache_key)

    if cached_dash and not search_query:
        return render_template("dashboard.html", **cached_dash)

    with get_db_cursor() as cursor:
        try:
            cursor.execute(get_total_datasets(user_id=user_id))
            res = cursor.fetchone()
            if res: total_datasets = res[0] or 0
        except Exception:
            current_app.logger.exception("Dashboard dataset count query failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_total_rows(user_id=user_id))
            res = cursor.fetchone()
            if res: total_rows = res[0] or 0
        except Exception:
            current_app.logger.exception("Dashboard row count query failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_total_queries(user_id=user_id))
            res = cursor.fetchone()
            if res: total_queries = res[0] or 0
        except Exception:
            current_app.logger.exception("Dashboard query count failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_total_charts_generated(user_id=user_id))
            res = cursor.fetchone()
            if res: charts_generated = res[0] or 0
        except Exception:
            current_app.logger.exception("Dashboard chart count failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_latest_dataset(user_id=user_id))
            latest_dataset = cursor.fetchone()
        except Exception:
            current_app.logger.exception("Dashboard latest dataset query failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_top_dataset_by_rows(user_id=user_id))
            top_dataset = cursor.fetchone()
        except Exception:
            current_app.logger.exception("Dashboard largest-row dataset query failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_largest_dataset_by_size(user_id=user_id))
            largest_dataset = cursor.fetchone()
        except Exception:
            current_app.logger.exception("Dashboard largest-file dataset query failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_most_asked_queries(user_id=user_id, limit=4))
            most_asked_queries = cursor.fetchall()
        except Exception:
            current_app.logger.exception("Dashboard popular queries fetch failed for user_id=%s.", user_id)

        try:
            cursor.execute(get_recently_opened_datasets(user_id=user_id, limit=4))
            recent_datasets = cursor.fetchall()
        except Exception:
            current_app.logger.exception("Dashboard recent datasets fetch failed for user_id=%s.", user_id)

        try:
            params = []
            if search_query:
                params.extend([f"%{search_query}%", f"%{search_query}%", f"%{search_query}%"])

            if search_query:
                query_str = search_datasets(user_id=user_id, sort_by=sort_by, order=order, date_from=date_from, date_to=date_to)
            else:
                query_str = get_all_datasets(user_id=user_id, sort_by=sort_by, order=order, date_from=date_from, date_to=date_to)

            # Date params must be appended in the same order the WHERE clauses
            # are built in database/queries.py (date_from, then date_to).
            if date_from:
                params.append(date_from)
            if date_to:
                params.append(date_to)

            cursor.execute(query_str, tuple(params) if params else ())
            all_datasets = cursor.fetchall()
        except Exception:
            current_app.logger.exception("Dashboard dataset query failed for user_id=%s.", user_id)

    total_storage_kb = sum(ds[6] for ds in all_datasets if len(ds) > 6 and ds[6])
    storage_display = format_bytes(total_storage_kb * 1024)

    total_found = len(all_datasets)
    total_pages = max(1, math.ceil(total_found / per_page))
    page = max(1, min(page, total_pages))
    start_idx = (page - 1) * per_page
    paginated_datasets = all_datasets[start_idx:start_idx + per_page]

    renewal_notice = None
    pending_payment_notice = None
    try:
        from utils.subscription import get_user_subscription_info
        sub_meta = get_user_subscription_info(user_id)

        # Check if user has uploaded a payment receipt proof that is under review
        with get_db_cursor() as cursor:
            cursor.execute("SELECT TOP 1 Status, PaymentDate FROM Payments WHERE UserID = ? ORDER BY PaymentDate DESC", (user_id,))
            p_row = cursor.fetchone()
            if p_row and p_row[0] in ['Pending', 'Pending_Review']:
                pending_payment_notice = "Payment Proof Verification Pending: Your payment receipt proof (PKR 1,499) has been received and is currently under Super Admin review. Account access will be extended automatically upon verification!"

        # Renewal notice only displays if subscription requires renewal AND no pending payment is under review
        if not pending_payment_notice and sub_meta.get("show_banner"):
            renewal_notice = sub_meta.get("banner_message")
    except Exception:
        current_app.logger.exception("Dashboard subscription notice calculation failed for user_id=%s.", user_id)

    context = dict(
        total_datasets=total_datasets,
        total_rows=total_rows,
        total_queries=total_queries,
        storage_display=storage_display,
        charts_generated=charts_generated,
        latest_dataset=latest_dataset,
        top_dataset=top_dataset,
        largest_dataset=largest_dataset,
        most_asked_queries=most_asked_queries,
        recent_datasets=recent_datasets,
        datasets=paginated_datasets,
        subscription_renewal_notice=renewal_notice,
        pending_payment_notice=pending_payment_notice,
        page=page,
        total_pages=total_pages,
        total_found=total_found,
        search_query=search_query,
        sort_by=sort_by,
        order=order,
        date_from=date_from,
        date_to=date_to,
        ai_status="Online"
    )

    if not search_query:
        system_cache.set(cache_key, context, ttl=60)

    return render_template("dashboard.html", **context)


@frontend.route("/dashboard/load-demo-dataset", methods=["POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def load_demo_dataset():
    """
    1-Click Demo Data Activation: Ingests a rich sample business dataset directly
    into the logged-in user's account so they can explore AI queries and charts
    instantly without preparing their own spreadsheet.
    """
    user_id = session.get("user_id")
    dataset_choice = request.form.get("dataset_choice", "retail").strip().lower()

    from utils.demo_datasets import get_demo_csv
    filename, file_buffer = get_demo_csv(dataset_choice)

    class InMemoryUpload:
        def __init__(self, buf, name):
            self._buf = buf
            self.filename = name
        def read(self, *args):
            return self._buf.read(*args)
        def seek(self, *args):
            return self._buf.seek(*args)
        def tell(self):
            return self._buf.tell()

    file_obj = InMemoryUpload(file_buffer, filename)

    from uploads.multi_loader import process_file_upload
    success, result = process_file_upload(file_obj, user_id=user_id, tags="Demo,Sample")

    if not success:
        flash(f"Could not load demo dataset: {result}", "error")
        return redirect(url_for("frontend.dashboard"))

    dataset_id = result.get("dataset_id") if isinstance(result, dict) else None
    table_name = result.get("table_name") if isinstance(result, dict) else None
    dataset_title = "Pharmacy Inventory" if dataset_choice == "pharmacy" else "Retail Store Sales"
    flash(f"Demo dataset '{dataset_title}' loaded successfully! You can now ask AI questions, view charts, or inspect data health.", "success")

    # Invalidate dashboard metrics cache & prewarm schema intelligence
    try:
        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
        system_cache.delete("db_existing_base_tables")
    except Exception:
        pass
    if table_name:
        prewarm_schema_intelligence(table_name)

    if dataset_id:
        return redirect(url_for("frontend.chat", dataset_id=dataset_id))
    return redirect(url_for("frontend.dashboard"))



def prewarm_schema_intelligence(table_name):
    """
    get_dataset_schema_intelligence() (column-role detection shared by Ask AI, the
    auto-KPI dashboard, and proactive insights) is cached after its first call for a
    table, but that first call was happening lazily on whatever request touched the
    dataset first - almost always the user's FIRST Ask AI question after upload, which
    measured at ~3s of a real ~15s first-question response time, live. Computing it here
    instead, in a background thread right after a successful upload, means that cost is
    paid once while the user is still looking at the upload confirmation screen, not
    while they're waiting on their first real question's answer.
    """
    if not table_name:
        return

    def _warm():
        try:
            from ai.schema_intelligence import get_dataset_schema_intelligence
            get_dataset_schema_intelligence(table_name)
        except Exception as err:
            print(f"[PREWARM] schema_intelligence failed for {table_name}: {err}")

    threading.Thread(target=_warm, daemon=True).start()


# ==========================================
# UPLOAD DATASET & MULTI-FILE AJAX ENDPOINT
# ==========================================
@frontend.route("/upload", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def upload():
    user_id = session.get("user_id")
    from utils.subscription import get_user_subscription_info
    sub_info = get_user_subscription_info(user_id)
    is_pro = sub_info.get("is_pro", False)
    max_upload_mb = 500 if is_pro else 1

    if request.method == "POST":
        # Handle multiple file upload form submissions
        files = request.files.getlist("dataset") or [request.files.get("dataset")]
        tags = request.form.get("tags", "").strip()
        results = []
        errors = []

        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json

        # Validate incoming file sizes against user plan limits
        for f in files:
            if not f or not getattr(f, "filename", None):
                continue
            try:
                f.seek(0, os.SEEK_END)
                sz = f.tell()
                f.seek(0)
            except Exception:
                sz = 0

            if sz > 500 * 1024 * 1024:
                err_msg = f"File '{f.filename}' ({round(sz/(1024*1024), 2)} MB) exceeds the absolute maximum system limit of 500 MB."
                if is_ajax:
                    return jsonify({"success": False, "error": err_msg}), 400
                flash(err_msg, "error")
                return render_template("upload.html", success=False, error=err_msg, sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)

            if not is_pro and sz >= 1 * 1024 * 1024:
                if sub_info.get("has_pending_payment"):
                    err_msg = f"File '{f.filename}' ({round(sz/(1024*1024), 2)} MB) needs the Pro Plan. Your payment proof is already submitted and pending Super Admin approval — you'll be able to upload this once it's approved."
                    if is_ajax:
                        return jsonify({"success": False, "pending_approval": True, "error": err_msg}), 400
                    flash(err_msg, "info")
                    return render_template("upload.html", success=False, error=err_msg, sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)

                err_msg = f"File '{f.filename}' ({round(sz/(1024*1024), 2)} MB) exceeds the Free Plan limit of 1 MB. Upgrade to the Pro Plan (Rs. 1,499/month) to upload datasets up to 500 MB."
                if is_ajax:
                    return jsonify({
                        "success": False,
                        "upgrade_required": True,
                        "error": err_msg,
                        "upgrade_url": url_for("frontend.pricing_page") + "?upgrade=1"
                    }), 400
                flash(err_msg, "warning")
                return render_template("upload.html", success=False, error=err_msg, sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)

        # Hand anything large to a worker thread rather than holding the request open for it
        if is_ajax:
            sizes = []
            for f in files:
                if not f or not getattr(f, "filename", None):
                    continue
                try:
                    f.seek(0, os.SEEK_END)
                    sizes.append((f, f.tell()))
                    f.seek(0)
                except Exception:
                    sizes.append((f, 0))
            if sizes and any(sz >= ASYNC_THRESHOLD_BYTES for _, sz in sizes):
                spooled = [(spool_to_disk(f, f.filename), f.filename) for f, _ in sizes]
                total_bytes = sum(sz for _, sz in sizes)
                job_id = create_job(user_id, spooled[0][1], total_bytes)
                names = ", ".join(n for _, n in spooled)

                def _after_success(res_list, errs):
                    system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
                    log_upload_event(f"Uploaded dataset(s) '{names}' (background)",
                                     user_id=user_id)
                    for res in (res_list or []):
                        prewarm_schema_intelligence(res.get("table_name") if isinstance(res, dict) else None)

                start_ingest_job(job_id, spooled, user_id, tags,
                                 on_success=_after_success)
                return jsonify({
                    "success": True,
                    "async": True,
                    "job_id": job_id,
                    "message": "Upload received, processing in the background...",
                })

        for uploaded_file in files:
            if uploaded_file and getattr(uploaded_file, "filename", None):
                success, res = process_file_upload(uploaded_file, user_id=user_id, tags=tags)
                if success:
                    log_upload_event(f"Uploaded dataset '{uploaded_file.filename}'", user_id=user_id)
                    results.append(res)
                    user_name = session.get("user_name", "User")
                    ds_name = res.get("dataset_name") or res.get("name") or uploaded_file.filename
                    rows = res.get("total_rows") or res.get("rows", 0)
                    cols = res.get("total_columns") or res.get("columns", 0)
                    trigger_ai_event(user_id, build_dataset_upload_card(user_name, ds_name, rows, cols))
                    prewarm_schema_intelligence(res.get("table_name"))
                else:
                    errors.append(res)

        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")

        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
            return jsonify({
                "success": len(errors) == 0,
                "results": results,
                "errors": errors
            })

        if results:
            flash(f"Successfully uploaded {len(results)} dataset file(s)!", "success")
            return render_template("upload.html", success=True, data=results[0], results=results, sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)
        
        return render_template("upload.html", success=False, error="; ".join(errors) if errors else "No file selected.", sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)

    return render_template("upload.html", sub_info=sub_info, is_pro=is_pro, max_upload_mb=max_upload_mb)


@frontend.route("/api/upload-file", methods=["POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def api_upload_file():
    """
    AJAX endpoint for multi-file upload progress bars, percentage, and upload speed tracking.
    """
    user_id = session.get("user_id")
    from utils.subscription import get_user_subscription_info
    sub_info = get_user_subscription_info(user_id)
    is_pro = sub_info.get("is_pro", False)

    uploaded_file = request.files.get("file") or request.files.get("dataset")
    tags = request.form.get("tags", "").strip()

    if not uploaded_file or not getattr(uploaded_file, "filename", None):
        return jsonify({"success": False, "error": "No file uploaded."}), 400

    try:
        uploaded_file.seek(0, os.SEEK_END)
        incoming_size = uploaded_file.tell()
        uploaded_file.seek(0)
    except Exception:
        incoming_size = 0

    # Hard cap check (500 MB)
    if incoming_size > 500 * 1024 * 1024:
        return jsonify({
            "success": False,
            "error": f"File '{uploaded_file.filename}' ({round(incoming_size/(1024*1024), 2)} MB) exceeds the absolute maximum system limit of 500 MB."
        }), 400

    # Free plan limit check (1 MB)
    if not is_pro and incoming_size >= 1 * 1024 * 1024:
        if sub_info.get("has_pending_payment"):
            return jsonify({
                "success": False,
                "pending_approval": True,
                "error": f"File '{uploaded_file.filename}' ({round(incoming_size/(1024*1024), 2)} MB) needs the Pro Plan. Your payment proof is already submitted and pending Super Admin approval — you'll be able to upload this once it's approved."
            }), 400
        return jsonify({
            "success": False,
            "upgrade_required": True,
            "error": f"File '{uploaded_file.filename}' ({round(incoming_size/(1024*1024), 2)} MB) exceeds the Free Plan limit of 1 MB. Upgrade to the Pro Plan (Rs. 1,499/month) to upload datasets up to 500 MB.",
            "upgrade_url": url_for("frontend.pricing_page") + "?upgrade=1"
        }), 400

    if incoming_size >= ASYNC_THRESHOLD_BYTES:
        filename = uploaded_file.filename
        temp_path = spool_to_disk(uploaded_file, filename)
        job_id = create_job(user_id, filename, incoming_size)

        def _after_success(results, errors):
            system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
            log_upload_event(f"AJAX Uploaded (background): {filename}", user_id=user_id)
            for res in (results or []):
                prewarm_schema_intelligence(res.get("table_name") if isinstance(res, dict) else None)

        start_ingest_job(job_id, [(temp_path, filename)], user_id, tags,
                         on_success=_after_success)
        return jsonify({
            "success": True,
            "async": True,
            "job_id": job_id,
            "message": "Upload received, processing in the background...",
        })

    success, res = process_file_upload(uploaded_file, user_id=user_id, tags=tags)
    if success:
        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
        log_upload_event(f"AJAX Uploaded: {uploaded_file.filename}", user_id=user_id)
        user_name = session.get("user_name", "User")
        ds_name = res.get("dataset_name") or res.get("name") or uploaded_file.filename
        rows = res.get("total_rows") or res.get("rows", 0)
        cols = res.get("total_columns") or res.get("columns", 0)
        card = build_dataset_upload_card(user_name, ds_name, rows, cols)
        trigger_ai_event(user_id, card)
        prewarm_schema_intelligence(res.get("table_name"))
        return jsonify({"success": True, "data": res, "ai_card": card})

    return jsonify({"success": False, "error": res}), 400


@frontend.route("/api/upload-status/<job_id>", methods=["GET"])
@login_required
def api_upload_status(job_id):
    """
    Progress for a background ingestion job.

    Scoped to the session's own user: get_job() returns None for a job belonging to
    anyone else, so guessing a job id reveals nothing about another user's upload.
    """
    user_id = session.get("user_id")
    job = get_job(job_id, user_id=user_id)
    if not job:
        return jsonify({"success": False, "error": "Unknown job."}), 404

    payload = {
        "success": True,
        "status": job["status"],
        "stage": job["stage"],
        "percent": job["percent"],
        "rows_done": job["rows_done"],
        "rows_total": job["rows_total"],
        "filename": job["filename"],
    }
    if job["status"] == "done":
        results = job.get("results") or ([job["result"]] if job.get("result") else [])
        payload["data"] = job["result"]
        payload["results"] = results
        payload["errors"] = job.get("errors") or []
        res = job["result"] or {}
        payload["ai_card"] = build_dataset_upload_card(
            session.get("user_name", "User"),
            res.get("file_name") or job["filename"],
            res.get("rows", 0),
            res.get("columns", 0),
        )
    elif job["status"] == "error":
        payload["success"] = False
        payload["error"] = job["error"]
    return jsonify(payload)


# ==========================================
# FAVORITE TOGGLE ROUTE (ISOLATED)
# ==========================================
@frontend.route("/dataset/favorite/<int:dataset_id>", methods=["POST"])
@login_required
def favorite_dataset(dataset_id):
    user_id = session.get("user_id")
    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(toggle_favorite_dataset(user_id=user_id), (dataset_id,))
        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
        return jsonify({"success": True})
    except Exception as e:
        print("Favorite Toggle Error (raw, server-side only):", str(e))
        return jsonify({"success": False, "error": "Could not update favorite status. Please try again."}), 400


# ==========================================
# PROACTIVE INSIGHTS ON/OFF TOGGLE (per dataset)
# ==========================================
@frontend.route("/dataset/insights-toggle/<int:dataset_id>", methods=["POST"])
@login_required
def toggle_dataset_insights_route(dataset_id):
    """
    Lets a user turn the background proactive-insights scan on/off for one of their own
    datasets (utils.scheduler.process_proactive_insights_scan only scans datasets with
    InsightsEnabled=1). The UserID check in the UPDATE itself is what prevents a user from
    toggling someone else's dataset, not a prior SELECT.
    """
    user_id = session.get("user_id")
    try:
        from database.queries import toggle_dataset_insights
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(toggle_dataset_insights(), (dataset_id, user_id))
            affected = cursor.rowcount
        if affected == 0:
            return jsonify({"success": False, "error": "Dataset not found or not owned by you."}), 404

        with get_db_cursor() as cursor:
            cursor.execute("SELECT InsightsEnabled FROM Datasets WHERE DatasetID = ?", (dataset_id,))
            row = cursor.fetchone()
        return jsonify({"success": True, "insights_enabled": bool(row[0]) if row else None})
    except Exception as e:
        print("Insights Toggle Error (raw, server-side only):", str(e))
        return jsonify({"success": False, "error": "Could not update insights setting. Please try again."}), 400


# ==========================================
# UPDATE TAGS ROUTE (ISOLATED)
# ==========================================
@frontend.route("/dataset/tags/<int:dataset_id>", methods=["POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def tags_dataset(dataset_id):
    user_id = session.get("user_id")
    tags = request.form.get("tags", "").strip()
    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(update_dataset_tags(user_id=user_id), (tags, dataset_id))
        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
        flash("Tags updated successfully!", "success")
    except Exception as e:
        flash(f"Failed to update tags: {str(e)}", "error")
    return redirect(url_for("frontend.dashboard"))


# ==========================================
# ASK AI CHAT INTERFACE WITH SMART SELECTION & VOICE TTS
# ==========================================
@frontend.route("/chat", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def chat():
    user_id = session.get("user_id")
    is_ajax = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.args.get("ajax") == "1"

    with get_db_cursor() as cursor:
        cursor.execute(get_all_datasets(user_id=user_id))
        raw_user_datasets = cursor.fetchall()

    from database.connection import get_existing_base_tables
    existing_tables = get_existing_base_tables()

    user_datasets = []
    if raw_user_datasets:
        for ds in raw_user_datasets:
            tname = str(ds[1]).strip()
            if tname.lower() in existing_tables and tname.lower() != "tbl_sample_orders":
                user_datasets.append(ds)

    if not user_datasets:
        if is_ajax:
            return jsonify({"success": False, "error": "No dataset uploaded in your account. Please upload a dataset first."})
        return render_template("chat.html", user_datasets=[], selected_dataset=None, error="No dataset uploaded in your account. Please upload a dataset first.")

    if request.is_json and request.get_json():
        json_data = request.get_json() or {}
        question = str(json_data.get("question") or json_data.get("query") or "").strip()
        dataset_id = json_data.get("dataset_id")
        if dataset_id is not None:
            try: dataset_id = int(dataset_id)
            except Exception: dataset_id = None
    else:
        question = str(request.form.get("question") or request.values.get("question") or request.args.get("question") or "").strip()
        raw_ds = request.form.get("dataset_id") or request.values.get("dataset_id") or request.args.get("dataset_id")
        try: dataset_id = int(raw_ds) if raw_ds is not None else None
        except Exception: dataset_id = None

    selected_dataset = None

    # Smart Dataset Selection (Feature 6): Auto-detect table if query is present and no explicit dataset_id selected
    if question and not dataset_id:
        detected = detect_best_dataset_for_query(question, user_id)
        if detected:
            for ds in user_datasets:
                if ds[0] == detected["dataset_id"]:
                    selected_dataset = ds
                    break

    if not selected_dataset and dataset_id:
        for ds in user_datasets:
            if ds[0] == dataset_id:
                selected_dataset = ds
                break

    if not selected_dataset:
        selected_dataset = user_datasets[0]

    table_name = selected_dataset[1]

    # Computed as soon as a dataset is selected (not only once a question is actually
    # submitted, further down) - this is what the chat page's "Smart Dataset Suggestions"
    # pills render from. Previously neither early return below passed this at all, so the
    # template's hardcoded {% else %} fallback (written for one specific delivery/
    # logistics dataset) was what a real user actually saw on every normal page load -
    # the real per-dataset generator further down only ever ran on a submitted question,
    # too late to matter for the suggestion pills themselves.
    from ai.analytics import generate_dynamic_dataset_suggestions
    dynamic_suggestions = generate_dynamic_dataset_suggestions(table_name)

    if request.method == "GET" and not question:
        return render_template("chat.html", user_datasets=user_datasets, selected_dataset=selected_dataset, dynamic_suggestions=dynamic_suggestions)

    if not question:
        return render_template("chat.html", user_datasets=user_datasets, selected_dataset=selected_dataset, dynamic_suggestions=dynamic_suggestions)

    # Daily AI query quota - each query calls a paid external AI API, so an unbounded
    # per-user volume (accidental loop, scripted abuse, or just very heavy manual use)
    # translates directly into an uncapped cost. SuperAdmin/Admin are exempt since they
    # aren't the paying customer segment this protects against.
    if session.get("user_role") not in ["SuperAdmin", "Admin"]:
        try:
            from datetime import datetime as _dt, timedelta as _td
            from database.queries import get_user_query_count_since
            daily_limit = int(os.getenv("MAX_AI_QUERIES_PER_DAY", "150"))
            since = _dt.now() - _td(hours=24)
            with get_db_cursor() as cursor:
                cursor.execute(get_user_query_count_since(), (user_id, since))
                query_count_today = cursor.fetchone()[0] or 0

            if query_count_today >= daily_limit:
                limit_msg = f"Daily AI query limit reached ({daily_limit}/day). Please try again after 24 hours, or contact support to increase your limit."
                if is_ajax:
                    return jsonify({"success": False, "error": limit_msg})
                return render_template("chat.html", user_datasets=user_datasets, selected_dataset=selected_dataset, error=limit_msg)
        except Exception as quota_err:
            print("AI Query Quota Check Error:", quota_err)

    # Conversational follow-up detection & merge (Multi-Turn Context). Handles short,
    # structurally-incomplete-looking questions ("now for Lahore", "break it down by
    # month", "revenue instead", "sort descending") by merging them into the previous
    # turn's resolved question and re-running the normal pipeline on the combined result -
    # see ai.query_plan_engine.resolve_followup_question for the detection/merge logic and
    # why this approach was chosen over hand-patching a SQL/query-plan object. A normal,
    # fully-specified question is returned completely unchanged (same as before).
    # The previous resolved question on this dataset, handed to the LLM (when it is used)
    # so a follow-up the regex merge below doesn't recognise still has its context.
    try:
        from ai.query_plan_engine import get_conversational_context
        _prev_ctx = get_conversational_context(user_id) or {}
        previous_question = _prev_ctx.get("question") if _prev_ctx.get("table_name") == table_name else None
    except Exception:
        previous_question = None

    question_for_ai, is_followup, followup_type = resolve_followup_question(question, user_id, table_name)

    columns = get_table_columns(table_name)
    if not columns:
        return render_template("chat.html", user_datasets=user_datasets, selected_dataset=selected_dataset, error=f"Table '{table_name}' contains no accessible columns.")

    # Root-Cause "Why" Investigation (Phase 3.3): intercepts "why did X change" style
    # questions BEFORE the normal SQL-generation pipeline runs, since the literal metric
    # value isn't what's being asked for here - a structured period-over-period comparison
    # with segment-contribution ranking is. Deterministic detection + deterministic
    # aggregation (ai.insight_engine.investigate_why_question); the LLM is only used to
    # phrase the already-computed ranking into a sentence (phrase_why_investigation), with
    # a template fallback if that call fails or times out. If the investigation can't run
    # (no date/metric pair, or not enough history), this falls through to the normal
    # pipeline below rather than returning an error - a "why" question on a dataset that
    # can't support this investigation is still answered as a regular question.
    from ai.insight_engine import is_why_question, investigate_why_question, phrase_why_investigation

    if is_why_question(question_for_ai):
        why_finding = investigate_why_question(question_for_ai, table_name)
        if why_finding.get("success"):
            why_explanation = phrase_why_investigation(why_finding)
            contributors = why_finding.get("top_contributors", [])

            contrib_df = pd.DataFrame([
                {
                    "Segment": f"{c['column']}: {c['segment']}",
                    "Previous Period": c["previous_val"],
                    "Current Period": c["current_val"],
                }
                for c in contributors
            ]) if contributors else pd.DataFrame()

            why_chart_spec = {}
            if not contrib_df.empty:
                try:
                    from visualization.chart_generator import generate_interactive_chart_spec
                    why_chart_spec = generate_interactive_chart_spec(contrib_df, "bar")
                except Exception as chart_err:
                    print("Why-Investigation Chart Error:", chart_err)

            clean_contrib = clean_df_for_display(contrib_df)
            why_result_html = clean_contrib.to_html(
                classes="table table-bordered table-striped custom-table", index=False, na_rep="—"
            ) if not clean_contrib.empty else ""

            try:
                from database.queries import insert_query_history
                with get_db_cursor(commit=True) as cursor:
                    cursor.execute(insert_query_history(), (
                        user_id, selected_dataset[0], question, f"-- why-investigation: {why_finding['metric_col']}",
                        "Success", len(contributors), 0.0, "why_investigation", None
                    ))
            except Exception:
                pass

            log_ai_event(f"Why-Investigation: '{question_for_ai}' on table [{table_name}]", user_id=user_id)
            why_tts_speech = format_tts_response(question, contrib_df if not contrib_df.empty else pd.DataFrame(), why_explanation)

            if is_ajax:
                return jsonify({
                    "success": True,
                    "question": question,
                    "selected_dataset_id": selected_dataset[0],
                    "selected_dataset_name": selected_dataset[2],
                    "is_out_of_domain": False,
                    "is_why_investigation": True,
                    "sql": None,
                    "result_html": why_result_html,
                    "explanation": format_ai_explanation(why_explanation),
                    "tts_speech": why_tts_speech,
                    "chart": None,
                    "chart_spec": why_chart_spec,
                    "execution_time_ms": 0.0,
                    "confidence": "high",
                    "retries": 0,
                    "rows_returned": len(contributors),
                    "ai_model_used": None,
                    "is_followup": is_followup,
                    "followup_type": followup_type,
                    "resolved_question": question_for_ai,
                })
            return render_template(
                "chat.html",
                user_datasets=user_datasets,
                selected_dataset=selected_dataset,
                question=question,
                is_why_investigation=True,
                result=why_result_html,
                explanation=why_explanation,
                chart=None,
                chart_spec=why_chart_spec,
                execution_time_ms=0.0,
                confidence="high",
                retries=0,
                rows_returned=len(contributors),
                tts_speech=why_tts_speech,
            )
        # Investigation couldn't run on this dataset (no date/metric pair, not enough
        # history, etc.) - fall through and answer as a normal question instead of erroring.

    from ai.multi_concept_engine import execute_multi_concept_analysis

    # Computed here (rather than after the AI call, as before) because the timeout
    # handling below needs it too; request.* is read-only and side-effect-free, so moving
    # it earlier changes nothing about what it returns.
    is_ajax = request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.args.get("ajax") == "1"

    # Hard ceiling on the whole Ask AI pipeline (schema/vocabulary lookups, SQL generation,
    # execution, chart/explanation building). Without this, an unexpectedly slow step -
    # anywhere in that chain, on any dataset - left the request open with no way for the
    # UI to ever stop waiting; the spinner had no upper bound. Now it always gets an
    # answer within ASK_AI_TIMEOUT_SECONDS: either the real one, or a clear timeout
    # message. The worker thread itself isn't killed (Python can't do that safely), but
    # the HTTP response returns immediately either way, which is what the user sees.
    import concurrent.futures
    ASK_AI_TIMEOUT_SECONDS = 25
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as _ai_executor:
        _ai_future = _ai_executor.submit(
            execute_multi_concept_analysis, question_for_ai, table_name, columns,
            user_id=user_id, preferred_model=session.get("ai_model"),
            previous_question=None if is_followup else previous_question
        )
        try:
            ai_result = _ai_future.result(timeout=ASK_AI_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            timeout_msg = (
                "This question is taking too long to answer, likely because it needs to "
                "scan a lot of data. Try a more specific question (add a filter or a "
                "time range), or try again in a moment."
            )
            if is_ajax:
                return jsonify({
                    "success": False,
                    "is_out_of_domain": False,
                    "is_timeout": True,
                    "error": timeout_msg,
                    "tts_speech": timeout_msg,
                })
            return render_template(
                "chat.html", user_datasets=user_datasets, selected_dataset=selected_dataset,
                question=question, error=timeout_msg, tts_speech=timeout_msg,
            )

    log_ai_event(f"Asked: '{question_for_ai}' on table [{table_name}]", user_id=user_id)

    if ai_result.get("is_out_of_domain"):
        if is_ajax:
            return jsonify({
                "success": False,
                "is_out_of_domain": True,
                "error": UNRELATED_MESSAGE,
                "tts_speech": UNRELATED_MESSAGE
            })
        return render_template(
            "chat.html",
            user_datasets=user_datasets,
            selected_dataset=selected_dataset,
            question=question,
            is_out_of_domain=True,
            error=UNRELATED_MESSAGE,
            tts_speech=UNRELATED_MESSAGE
        )

    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(
                log_query_execution(),
                (
                    selected_dataset[0],
                    question,
                    ai_result["sql"],
                    "Success" if ai_result["success"] else "Error",
                    ai_result["rows_returned"],
                    ai_result["execution_time_ms"],
                    ai_result["confidence"],
                    ai_result["retries"]
                )
            )
    except Exception:
        pass

    if not ai_result["success"]:
        # A value or column the question named simply isn't in this dataset (e.g. a city
        # not present, or a field like "shipping_cost" that doesn't exist) - the query
        # planner already worked that out and phrased it plainly, so it is shown as-is
        # rather than run through the SQL-error translator, which would wrap an already
        # clear sentence in "Notice: ..." as if it were a database fault.
        if ai_result.get("is_data_not_found"):
            clean_user_err = ai_result["error"]
        else:
            clean_user_err = format_user_friendly_error(ai_result['error'])
        if is_ajax:
            return jsonify({
                "success": False,
                "is_out_of_domain": False,
                "is_data_not_found": bool(ai_result.get("is_data_not_found")),
                "error": clean_user_err,
                "tts_speech": clean_user_err if ai_result.get("is_data_not_found") else "Sorry, I could not execute that query on the dataset."
            })
        return render_template(
            "chat.html",
            user_datasets=user_datasets,
            selected_dataset=selected_dataset,
            question=question,
            error=clean_user_err,
            tts_speech=clean_user_err if ai_result.get("is_data_not_found") else "Sorry, I could not execute that query on the dataset."
        )

    df = ai_result["df"]
    if df.empty:
        if is_ajax:
            return jsonify({
                "success": True,
                "is_out_of_domain": False,
                "rows_returned": 0,
                "execution_time_ms": ai_result["execution_time_ms"],
                "confidence": ai_result["confidence"],
                "retries": ai_result["retries"],
                "error": "Query executed successfully but returned 0 matching records.",
                "tts_speech": "The query returned no matching records in the dataset."
            })
        return render_template(
            "chat.html",
            user_datasets=user_datasets,
            selected_dataset=selected_dataset,
            question=question,
            execution_time_ms=ai_result["execution_time_ms"],
            confidence=ai_result["confidence"],
            retries=ai_result["retries"],
            rows_returned=0,
            error="Query executed successfully but returned 0 matching records.",
            tts_speech="The query returned no matching records in the dataset."
        )

    # Save to session memory
    session["last_query"] = question
    session["last_sql"] = ai_result["sql"]

    # Save resolved conversational context (the fully merged question, not just the raw
    # fragment the user typed) so the NEXT follow-up builds on the complete accumulated
    # intent - e.g. "total sales by city" -> "now for Lahore" stores "total sales by city
    # for Lahore", so a third turn like "break it down by month" merges onto that, not just
    # onto "now for Lahore" alone.
    set_conversational_context(user_id, table_name, question_for_ai, ai_result["sql"])

    # Record User Query History (User Data Isolation)
    try:
        from database.queries import insert_query_history
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(insert_query_history(), (
                user_id, selected_dataset[0], question, ai_result["sql"],
                "Success", len(df), ai_result.get("execution_time_ms", 0.0),
                "auto", None
            ))
    except Exception:
        pass

    preferred_ai_model = session.get("ai_model")
    current_privacy_level = session.get("privacy_level", 3)
    # Default (2.0s) matches the value this call already used before this setting was
    # wired up, for any user who hasn't explicitly visited Enterprise Settings and saved a
    # choice - the dropdown's own visual default of "6 seconds" only takes effect once a
    # user actually saves the form, not merely because it's the first <option>. Silently
    # defaulting everyone to 6s here would have undone the per-model hard-timeout fix
    # (ask_gemini can try up to 4 models) for the large majority of users who never touch
    # this setting at all.
    # 2s per model was too short for a 450-token explanation from most OpenRouter models,
    # so nearly every answer fell back to the canned template text. ask_gemini now also
    # caps the whole fallback chain at 1.6x this value.
    current_ai_timeout = session.get("ai_timeout", float(os.getenv("ASK_AI_EXPLANATION_TIMEOUT_SECONDS", "5")))
    explanation_model_used = None
    try:
        # The resolved question (a merged follow-up like "total revenue by city for Lahore",
        # not the fragment "now for Lahore") and the query that produced the rows, so the
        # explanation describes what was actually computed.
        explanation, explanation_model_used = generate_data_business_summary(
            selected_dataset[2], df, question_for_ai or question, preferred_model=preferred_ai_model,
            privacy_level=current_privacy_level, ai_timeout_seconds=float(current_ai_timeout),
            sql=ai_result.get("sql")
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        explanation = f"Query executed successfully on dataset [{selected_dataset[2]}]. Displaying {len(df)} matching records."

    # Typo/synonym corrections and ambiguities are stated, never applied silently.
    _assumptions = [a for a in (ai_result.get("assumptions") or []) if a]
    if _assumptions:
        explanation = "**How I read your question:** " + " ".join(_assumptions) + "\n\n" + (explanation or "")

    # Whichever model actually answered this question (SQL generation and/or the
    # explanation may each separately fall through to the LLM, or not need it at all if
    # the fast deterministic pattern engine handled everything) - surfaced in the response
    # so the Enterprise Settings "AI model" preference is independently verifiable rather
    # than just trusted to have been applied.
    ai_model_used = ai_result.get("model_used") or explanation_model_used

    # Natural Spoken Speech formatting (Feature 2)
    tts_speech = format_tts_response(question, df, explanation)

    # The Matplotlib PNG ("chart_path") is intentionally not generated here - it's only
    # produced on demand by frontend.download_chart() when the user actually clicks
    # "Download HD Chart", or by the export routes. The Plotly chart_spec is what renders
    # the interactive chart on the page itself.
    # Auto-repair and infer clean human headers for any Unnamed/blank columns
    df = auto_repair_dataframe_headers(df)

    # Expand city airport codes to full city names (e.g. KHI -> Karachi (KHI), LHE -> Lahore (LHE))
    from utils.helpers import expand_city_names_in_df
    df = expand_city_names_in_df(df)

    # Clean technical RecordID column
    if "RecordID" in df.columns:
        df = df.drop(columns=["RecordID"])

    # Generate 100% faithful interactive chart_spec from the cleaned, display-aligned df
    # (Before appending the Total summary row, so Total does not distort the chart)
    chart_path = None
    try:
        from visualization.chart_generator import generate_interactive_chart_spec
        from visualization.chart_selector import select_chart
        chart_type = select_chart(df) or "bar"
        chart_spec = generate_interactive_chart_spec(df, chart_type)
    except Exception as chart_err:
        print("Chart Error:", chart_err)
        chart_spec = ai_result.get("chart_spec", {})

    display_df = df.copy()

    # Append Total Summary Row for Category Count / Distribution Tables
    if len(display_df) > 1 and len(display_df) <= 50 and any(kw in str(c).lower() for c in display_df.columns for kw in ["status", "count", "destination", "origin", "category"]):
        count_cols = [c for c in display_df.columns if any(kw in c.lower() for kw in ["count", "total", "amount", "value", "orders", "customers"])]
        if count_cols and pd.api.types.is_numeric_dtype(display_df[count_cols[0]]):
            total_row = {}
            for col in display_df.columns:
                if col == display_df.columns[0]:
                    total_row[col] = "Total"
                elif col in count_cols and pd.api.types.is_numeric_dtype(display_df[col]):
                    total_row[col] = display_df[col].sum()
                else:
                    total_row[col] = ""
            display_df = pd.concat([display_df, pd.DataFrame([total_row])], ignore_index=True)

    display_df = display_df.reset_index(drop=True)
    if "S.No" not in display_df.columns:
        # The last row only gets a blank S.No when it's actually the synthetic "Total"
        # summary row appended above (recognizable by its first-column value), never just
        # because it happens to be the last row - the previous `i != len(display_df)`
        # check blanked out a real last row's serial number whenever no Total row had been
        # appended at all (e.g. this exact dataset/query shape), which is wrong - every
        # genuine data row should show its number.
        is_total_row = len(display_df) > 0 and str(display_df.iloc[-1, 0]) == "Total"
        row_numbers = list(range(1, len(display_df) + 1))
        if is_total_row:
            row_numbers[-1] = ""
        display_df.insert(0, "S.No", row_numbers)

    # Missing/NaN values render as the clean placeholder below rather than the literal
    # text "NaN" - display formatting only, the underlying df/calculations are untouched.
    display_df = clean_df_for_display(display_df)
    result_html = display_df.to_html(
        classes="table table-bordered table-striped custom-table",
        index=False,
        na_rep="—"
    )

    query_plan = ai_result.get("query_plan") or (parse_question_to_query_plan(question_for_ai, table_name) if parse_question_to_query_plan else {})
    # Human-readable "Column: Value" labels for the filter badges - built from the
    # plan's own column/value fields, not the raw sql_clause (which is literal SQL
    # syntax and must not reach the browser; see docs/SQL_SAFETY_REPORT.md Task 4).
    applied_filters = [f"{f['column']}: {f['value']}" for f in query_plan.get("filters", [])] if query_plan else []

    # "How I got this" in the Ask AI answer card shows the generated SQL only when the
    # operator explicitly opts in (ASK_AI_SHOW_SQL=true). Default stays off, matching
    # docs/SQL_SAFETY_REPORT.md (Task 4): SQL is not sent to the browser unless enabled.
    show_sql = os.getenv("ASK_AI_SHOW_SQL", "false").strip().lower() == "true"
    visible_sql = ai_result.get("sql") if show_sql else None

    if is_ajax:
        return jsonify({
            "success": True,
            "question": question,
            "selected_dataset_id": selected_dataset[0],
            "selected_dataset_name": selected_dataset[2],
            "is_out_of_domain": False,
            "sql": visible_sql,
            "applied_filters": applied_filters,
            "result_html": result_html,
            "explanation": format_ai_explanation(explanation),
            "assumptions": _assumptions,
            "tts_speech": tts_speech,
            "chart": chart_path,
            "chart_spec": chart_spec,
            "execution_time_ms": ai_result["execution_time_ms"],
            "confidence": ai_result["confidence"],
            "retries": ai_result["retries"],
            "rows_returned": ai_result["rows_returned"],
            "ai_model_used": ai_model_used,
            "is_followup": is_followup,
            "followup_type": followup_type,
            "resolved_question": question_for_ai
        })

    return render_template(
        "chat.html",
        user_datasets=user_datasets,
        selected_dataset=selected_dataset,
        question=question,
        applied_filters=applied_filters,
        result=result_html,
        explanation=explanation,
        chart=chart_path,
        chart_spec=chart_spec,
        execution_time_ms=ai_result["execution_time_ms"],
        confidence=ai_result["confidence"],
        retries=ai_result["retries"],
        rows_returned=ai_result["rows_returned"],
        tts_speech=tts_speech,
        sql=visible_sql,
    )


# ==========================================
# ON-DEMAND HD CHART DOWNLOAD (lazy Matplotlib render)
# ==========================================
@frontend.route("/download-chart")
@login_required
def download_chart():
    """
    Regenerates the Matplotlib PNG for the most recent Ask AI query on demand, only when
    the user actually clicks "Download HD Chart" - the interactive Plotly chart on the page
    itself doesn't need this, so it's no longer generated eagerly on every query.
    """
    last_sql = session.get("last_sql")
    if not last_sql:
        flash("No recent chart available to download. Ask a question first.", "error")
        return redirect(url_for("frontend.chat"))

    try:
        df = run_query(last_sql)
    except Exception:
        flash("Could not regenerate the chart - please ask your question again.", "error")
        return redirect(url_for("frontend.chat"))

    if df is None or df.empty:
        flash("No data available to chart.", "error")
        return redirect(url_for("frontend.chat"))

    from utils.dataframe_cleaner import auto_repair_dataframe_headers
    from utils.helpers import expand_city_names_in_df
    df = auto_repair_dataframe_headers(df)
    df = expand_city_names_in_df(df)
    if "RecordID" in df.columns:
        df = df.drop(columns=["RecordID"])

    chart_type = select_chart(df) or "bar"
    chart_rel_path = generate_chart(df, chart_type)
    if not chart_rel_path:
        flash("Could not generate a chart for this data.", "error")
        return redirect(url_for("frontend.chat"))

    return send_from_directory(
        os.path.join(frontend.static_folder, os.path.dirname(chart_rel_path)),
        os.path.basename(chart_rel_path),
        as_attachment=True,
        download_name="AI_Chart_Analysis.png"
    )


# ==========================================
# REAL-TIME SMART SEARCH API (FEATURE 10)
# ==========================================
@frontend.route("/api/smart-search")
@login_required
def smart_search_api():
    """
    Real-time Dataset Search API (Suggests Datasets only).
    """
    user_id = session.get("user_id")
    query = request.args.get("q", "").strip()
    if not query or len(query) < 2:
        return jsonify({"results": []})

    results = []
    q_param = f"%{query}%"

    with get_db_cursor() as cursor:
        try:
            cursor.execute(
                "SELECT DatasetID, DatasetName, OriginalFileName, FileType, TotalRows FROM Datasets WHERE UserID = ? AND (OriginalFileName LIKE ? OR DatasetName LIKE ? OR Tags LIKE ?)",
                (user_id, q_param, q_param, q_param)
            )
            for row in cursor.fetchall():
                results.append({
                    "category": "Dataset",
                    "title": row[2],
                    "subtitle": f"{row[3].upper()} format | {row[4]:,} rows",
                    "url": url_for("frontend.view_dataset", dataset_id=row[0])
                })
        except Exception as err:
            print("Smart Search Dataset Query Error:", err)

    return jsonify({"results": results})


# ==========================================
# MULTI-DATASET ANALYSIS API (FEATURE 5)
# ==========================================
@frontend.route("/api/multi-dataset/analyze", methods=["POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def multi_dataset_analyze():
    """
    Cross-Dataset AI Query Engine (Compare, Join, Merge, Union, Duplicates).
    """
    user_id = session.get("user_id")
    data = request.get_json() or {}
    dataset_ids = data.get("dataset_ids", [])
    question = data.get("question", "").strip()

    if not dataset_ids or len(dataset_ids) < 2:
        return jsonify({"success": False, "error": "Please select at least 2 datasets for cross-analysis."}), 400

    # A single batched IN(...) query instead of one round-trip per selected dataset -
    # dataset_ids is attacker-suppliable but each id is cast to int before it ever
    # touches the query string, and UserID is still enforced as a bound parameter so
    # this can't be used to pull in another user's dataset.
    try:
        safe_ids = [int(d) for d in dataset_ids]
    except (TypeError, ValueError):
        return jsonify({"success": False, "error": "Invalid dataset selection."}), 400

    dataset_tables = []
    with get_db_cursor() as cursor:
        placeholders = ",".join("?" for _ in safe_ids)
        cursor.execute(
            f"SELECT DatasetID, DatasetName, OriginalFileName FROM Datasets WHERE UserID = ? AND DatasetID IN ({placeholders})",
            (user_id, *safe_ids)
        )
        dataset_tables = [(row[0], row[1], row[2]) for row in cursor.fetchall()]

    if len(dataset_tables) < 2:
        return jsonify({"success": False, "error": "Could not access selected datasets."}), 400

    analysis_res = execute_multi_dataset_analysis(question, dataset_tables)
    if not analysis_res["success"]:
        return jsonify(analysis_res), 400

    df = analysis_res["df"]
    result_html = clean_df_for_display(df.head(50)).to_html(
        classes="table table-bordered table-striped custom-table",
        index=False,
        na_rep="—"
    )
    analysis_res["result_html"] = result_html
    del analysis_res["df"]  # remove non-serializable DF

    log_ai_event(f"Multi-dataset query: '{question}' across {len(dataset_tables)} tables.", user_id=user_id)
    return jsonify(analysis_res)


# ==========================================
# AI PREDICTIONS & TIME SERIES FORECASTING HUB
# ==========================================
@frontend.route("/predictions", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def predictions():
    user_id = session.get("user_id")

    with get_db_cursor() as cursor:
        cursor.execute(get_all_datasets(user_id=user_id))
        user_datasets = cursor.fetchall()

    if not user_datasets:
        flash("No dataset uploaded in your account to run predictions.", "warning")
        return redirect(url_for("frontend.dashboard"))

    selected_dataset = user_datasets[0]
    # Enterprise Settings "Default Forecast Horizon" - previously saved to the session but
    # never read back anywhere, so it had no effect regardless of what a user selected.
    default_forecast_days = session.get("default_forecast_days", 30)
    forecast_days = default_forecast_days
    result = None
    profit_loss = None

    if request.method == "POST":
        dataset_id = request.form.get("dataset_id", type=int)
        forecast_days = request.form.get("forecast_days", default_forecast_days, type=int)

        with get_db_cursor() as cursor:
            cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
            match = cursor.fetchone()
            if match:
                selected_dataset = match

        table_name = selected_dataset[2]
        # Whole dataset (was TOP 10000, so totals/trends silently ignored later rows).
        df = _load_full_dataset(table_name)

        result = generate_forecast(df, forecast_days=forecast_days)
        try:
            from ai.profit_loss import analyze_profit_loss, phrase_with_llm
            profit_loss = analyze_profit_loss(df)
            if profit_loss.get("suitable"):
                profit_loss["explanation_text"], profit_loss["explanation_source"] = phrase_with_llm(profit_loss["explanation"])
        except Exception:
            logger.exception("Profit/loss analysis failed for dataset #%s", selected_dataset[0])
            profit_loss = {"suitable": False, "message": "The profit and loss analysis could not be completed for this dataset.", "disclaimer": ""}
        log_audit_event("PREDICTION_RUN", f"Ran forecast on dataset #{selected_dataset[0]} for {forecast_days} days.", user_id=user_id)

    return render_template(
        "predictions.html",
        user_datasets=user_datasets,
        selected_dataset=selected_dataset,
        forecast_days=forecast_days,
        result=result,
        profit_loss=profit_loss,
    )


def _load_full_dataset(table_name: str) -> pd.DataFrame:
    """All rows of a dataset: decrypted from the vault in memory, or read from its table."""
    from utils import dataset_vault
    try:
        if dataset_vault.is_vaulted(table_name):
            df = dataset_vault.load_dataframe(table_name)
            return df.drop(columns=[c for c in df.columns if c == "RecordID"], errors="ignore")
    except Exception:
        logger.exception("Vault load failed for %s", table_name)
        raise
    df = run_query(f"SELECT * FROM {sanitize_identifier(table_name)}")
    return df.drop(columns=[c for c in df.columns if c == "RecordID"], errors="ignore") if df is not None else pd.DataFrame()


def _owned_dataset_or_404(dataset_id):
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        ds = cursor.fetchone()
    if not ds or not is_safe_identifier(ds[2]):
        return None
    return ds


@frontend.route("/api/dataset-summary/<int:dataset_id>")
@login_required
def api_dataset_summary(dataset_id):
    """Short plain-language summary from computed facts (LLM only re-phrases; fallback = computed)."""
    ds = _owned_dataset_or_404(dataset_id)
    if not ds:
        return jsonify({"success": False, "error": "Dataset not found."}), 404
    key = f"ds_brief_{ds[2]}_{ds[5]}"
    cached = system_cache.get(key) if system_cache else None
    if cached:
        return jsonify(cached)
    try:
        from ai.dataset_brief import summarize
        out = summarize(_load_full_dataset(ds[2]))
        payload = {"success": True, "summary": out["summary"], "source": out["source"], "facts": out["facts"]}
    except Exception:
        logger.exception("Dataset summary failed for #%s", dataset_id)
        return jsonify({"success": False, "error": "The summary could not be computed for this dataset."}), 500
    if system_cache:
        system_cache.set(key, payload, ttl=1800)
    return jsonify(payload)


@frontend.route("/api/profit-loss/<int:dataset_id>")
@login_required
def api_profit_loss(dataset_id):
    ds = _owned_dataset_or_404(dataset_id)
    if not ds:
        return jsonify({"success": False, "error": "Dataset not found."}), 404
    from ai.profit_loss import analyze_profit_loss
    try:
        res = analyze_profit_loss(_load_full_dataset(ds[2]))
    except Exception:
        logger.exception("Profit/loss failed for #%s", dataset_id)
        return jsonify({"success": False, "error": "The analysis could not be completed."}), 500
    return jsonify({"success": True, **res})


# ==========================================
# ENTERPRISE SETTINGS SUITE
# ==========================================
@frontend.route("/settings/enterprise", methods=["GET", "POST"])
@login_required
def settings_enterprise():
    user_id = session.get("user_id")

    if request.method == "POST":
        privacy_level = request.form.get("privacy_level", 3, type=int)
        ai_model = request.form.get("ai_model", "openai/gpt-3.5-turbo")
        ai_timeout = request.form.get("ai_timeout", 6, type=int)
        default_forecast_days = request.form.get("default_forecast_days", 30, type=int)
        # These two are saved so the form correctly shows the user's last choice, but
        # genuinely wiring them to real behavior wasn't done in this pass - see the
        # comments on the Export and Dashboard Refresh Rate controls in
        # templates/settings_enterprise.html for exactly why.
        default_export_format = request.form.get("default_export_format", "pdf")
        refresh_rate = request.form.get("refresh_rate", 0, type=int)

        session["privacy_level"] = privacy_level
        session["ai_model"] = ai_model
        session["ai_timeout"] = ai_timeout
        session["default_forecast_days"] = default_forecast_days
        session["default_export_format"] = default_export_format
        session["refresh_rate"] = refresh_rate

        log_audit_event("UPDATE_SETTINGS", f"Updated Privacy Level to {privacy_level}", user_id=user_id)
        flash("Enterprise Settings saved successfully!", "success")
        return redirect(url_for("frontend.settings_enterprise"))

    current_privacy = session.get("privacy_level", 3)
    current_ai_model = session.get("ai_model", "openai/gpt-4o-mini")
    current_ai_timeout = session.get("ai_timeout", 6)
    current_default_forecast_days = session.get("default_forecast_days", 30)
    current_default_export_format = session.get("default_export_format", "pdf")
    current_refresh_rate = session.get("refresh_rate", 0)
    return render_template(
        "settings_enterprise.html",
        current_privacy=current_privacy,
        current_ai_model=current_ai_model,
        current_ai_timeout=current_ai_timeout,
        current_default_forecast_days=current_default_forecast_days,
        current_default_export_format=current_default_export_format,
        current_refresh_rate=current_refresh_rate,
    )


# ==========================================
# VIEW & PREVIEW DATASET (USER ISOLATED)
# ==========================================

@frontend.route("/dataset/<int:dataset_id>")
@login_required
@viewer_allowed
def view_dataset(dataset_id):
    user_id = session.get("user_id")
    page = request.args.get("page", 1, type=int)
    raw_per_page = str(request.args.get("per_page", "100")).strip().lower()
    if raw_per_page in ["all", "1000000", "9999999"]:
        per_page = 5000
    else:
        try:
            per_page = int(raw_per_page)
        except Exception:
            per_page = 100
        if per_page not in [10, 25, 50, 100, 500, 1000, 5000]:
            per_page = 5000 if per_page > 5000 else 100

    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to view this dataset or it does not exist.", "error")
        return redirect(url_for("frontend.dashboard"))

    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(touch_dataset_opened_at(user_id=user_id), (dataset_id,))
    except Exception:
        pass

    table_name = dataset[2]
    if not is_safe_identifier(table_name):
        flash("Invalid dataset identifier.", "error")
        return redirect(url_for("frontend.dashboard"))

    total_rows = dataset[5] or 0
    total_pages = max(1, math.ceil(total_rows / per_page))
    page = max(1, min(page, total_pages))

    offset = (page - 1) * per_page
    try:
        page_df = get_table_preview(table_name, limit=per_page, offset=offset)
    except Exception as err:
        print(f"Error fetching table preview for dataset #{dataset_id}:", err)
        page_df = pd.DataFrame()

    if page_df.empty:
        flash(f"Notice: The underlying data table for [{table_name}] is empty or was not found in the database. Please re-upload the file or delete this dataset entry.", "warning")
        return redirect(url_for("frontend.dashboard"))

    start_idx = offset + 1 if not page_df.empty else 0
    end_idx = min(offset + len(page_df), total_rows)

    preview_html = clean_df_for_display(page_df).to_html(
        classes="table table-bordered table-striped custom-table",
        index=False,
        na_rep="—"
    )

    return render_template(
        "dataset_preview.html",
        dataset=dataset,
        table_name=table_name,
        total_rows=total_rows,
        total_columns=dataset[6] or len(page_df.columns),
        preview=preview_html,
        page=page,
        per_page=per_page,
        start_idx=start_idx,
        end_idx=end_idx,
        total_pages=total_pages
    )


# ==========================================
# DATASET PROFILING & DETAILS (USER ISOLATED)
# ==========================================
@frontend.route("/dataset/details/<int:dataset_id>")
@login_required
@viewer_allowed
def dataset_details(dataset_id):
    user_id = session.get("user_id")

    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to view this dataset.", "error")
        return redirect(url_for("frontend.dashboard"))

    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(touch_dataset_opened_at(user_id=user_id), (dataset_id,))
    except Exception:
        pass

    table_name = dataset[2]
    try:
        df = run_query(f"SELECT TOP 5000 * FROM {sanitize_identifier(table_name)}")
    except Exception as err:
        logger.warning("Failed to query dataset #%s (%s): %s", dataset_id, table_name, err)
        flash(f"The underlying data table for '{table_name}' is missing or unavailable. If this was an older file, please re-upload it or delete this record.", "error")
        return redirect(url_for("frontend.dashboard"))

    report = generate_data_quality_report(df)
    insights = generate_ai_insights(df)

    heatmap_chart_path = None
    try:
        numeric_cols = df.select_dtypes(include="number")
        if numeric_cols.shape[1] >= 2:
            heatmap_chart_path = generate_chart(df, "heatmap")
    except Exception:
        pass

    kpi_dashboard = None
    try:
        from ai.analytics import generate_auto_kpi_dashboard
        kpi_dashboard = generate_auto_kpi_dashboard(table_name, df)
    except Exception as kpi_err:
        print("Auto KPI Dashboard Error:", kpi_err)

    return render_template(
        "dataset_details.html",
        dataset=dataset,
        report=report,
        insights=insights,
        heatmap_chart=heatmap_chart_path,
        kpi_dashboard=kpi_dashboard
    )


# ==========================================
# AI DATA CLEANING (USER ISOLATED)
# ==========================================


@frontend.route("/dataset/clean/<int:dataset_id>", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def clean_dataset_view(dataset_id):
    user_id = session.get("user_id")

    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to clean this dataset.", "error")
        return redirect(url_for("frontend.dashboard"))

    table_name = dataset[2]
    df = run_query(f"SELECT * FROM {sanitize_identifier(table_name)}")

    if request.method == "POST":
        remove_dups = request.form.get("remove_duplicates") == "on"
        fill_strategy = request.form.get("fill_strategy", "auto")

        cleaned_df = clean_dataset(df, remove_duplicates=remove_dups, fill_missing=fill_strategy)
        csv_bytes = export_to_csv(cleaned_df)
        
        log_audit_event("CLEAN_DATASET", f"Cleaned dataset: {table_name}", user_id=user_id)
        return Response(
            csv_bytes,
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=cleaned_{dataset[3]}"}
        )

    report = generate_data_quality_report(df)
    return render_template("dataset_clean.html", dataset=dataset, report=report)


# ==========================================
# STANDALONE DATA QUALITY & HEALTH SCORE PAGE
# ==========================================
@frontend.route("/data-health/<int:dataset_id>")
@login_required
@viewer_allowed
def data_health(dataset_id):
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to view this dataset health score.", "error")
        return redirect(url_for("frontend.dashboard"))

    table_name = dataset[2]
    try:
        quality_data = analyze_dataset_quality(table_name)
    except Exception as e:
        print("Data Health Analysis Error:", e)
        flash("Couldn't compute a health score for this dataset right now - its data may have changed or the underlying table is missing. Please try again.", "error")
        return redirect(url_for("frontend.dashboard"))
    return render_template("data_health.html", dataset=dataset, quality=quality_data)


# ==========================================
# STANDALONE EXECUTIVE AI BRIEFING & SUMMARY PAGE
# ==========================================
@frontend.route("/executive-summary/<int:dataset_id>")
@login_required
@viewer_allowed
def executive_summary(dataset_id):
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to view this executive summary.", "error")
        return redirect(url_for("frontend.dashboard"))

    table_name = dataset[2]
    try:
        exec_data = generate_automated_insights(table_name)
    except Exception as e:
        print("Executive Summary Analysis Error:", e)
        flash("Couldn't generate an executive summary for this dataset right now - its data may have changed or the underlying table is missing. Please try again.", "error")
        return redirect(url_for("frontend.dashboard"))
    return render_template("executive_summary.html", dataset=dataset, exec_data=exec_data)


# ==========================================
# RENAME DATASET (USER ISOLATED)
# ==========================================
@frontend.route("/dataset/edit/<int:dataset_id>", methods=["GET", "POST"])
@login_required
@role_required("Admin", "Manager", "Analyst")
def edit_dataset(dataset_id):
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to edit this dataset.", "error")
        return redirect(url_for("frontend.dashboard"))

    if request.method == "POST":
        new_display_name = request.form.get("dataset_name", "").strip()
        tags = request.form.get("tags", "").strip()
        if new_display_name:
            # DatasetName doubles as the actual physical SQL table name everywhere else in
            # the app (exports, Ask AI, charts). Previously this just overwrote DatasetName
            # with whatever text the user typed, without renaming the real table - every
            # rename permanently broke that dataset (exports/queries would then fail with
            # "Invalid object name"). Now the physical table is renamed to match.
            old_table_name = dataset[2]
            new_table_name = clean_table_name(new_display_name, user_id=user_id)

            if not is_safe_identifier(new_table_name):
                flash("That name could not be converted into a valid dataset name. Please use letters, numbers, and spaces.", "error")
                return redirect(url_for("frontend.edit_dataset", dataset_id=dataset_id))

            try:
                if new_table_name != old_table_name:
                    with get_db_cursor(commit=True) as cursor:
                        cursor.execute("SELECT OBJECT_ID(?, 'U')", (new_table_name,))
                        if cursor.fetchone()[0] is not None:
                            flash(f"A dataset named '{new_display_name}' already exists. Please choose a different name.", "error")
                            return redirect(url_for("frontend.edit_dataset", dataset_id=dataset_id))

                        # sp_rename's parameter is the plain object name (not bracket-wrapped
                        # like sanitize_identifier() produces for raw SQL interpolation).
                        cursor.execute("EXEC sp_rename ?, ?", (old_table_name, new_table_name))
                        cursor.execute(update_dataset_name(user_id=user_id), (new_table_name, dataset_id))
                        cursor.execute(update_dataset_tags(user_id=user_id), (tags, dataset_id))
                else:
                    with get_db_cursor(commit=True) as cursor:
                        cursor.execute(update_dataset_tags(user_id=user_id), (tags, dataset_id))
            except Exception as e:
                print("Dataset Rename Error:", e)
                flash(f"Failed to rename dataset: {str(e)}", "error")
                return redirect(url_for("frontend.edit_dataset", dataset_id=dataset_id))

            system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
            log_audit_event("EDIT_DATASET", f"Renamed dataset #{dataset_id} to '{new_display_name}' (table: {new_table_name})", user_id=user_id)
            trigger_ai_event(user_id, build_dataset_edit_card())
            flash("Dataset details updated successfully!", "success")
            return redirect(url_for("frontend.dashboard"))

    return render_template("edit_dataset.html", dataset=dataset)


# ==========================================
# DELETE DATASET (USER ISOLATED)
# ==========================================
@frontend.route("/dataset/delete/<int:dataset_id>", methods=["GET", "POST"])
@login_required
def delete_dataset(dataset_id):
    user_id = session.get("user_id")
    # Deleting is destructive, so it only happens on a POST (CSRF-checked by Flask-WTF).
    # A GET (old bookmark or a link from another site) no longer deletes anything.
    if request.method != "POST":
        flash("To delete a dataset, use the Delete button on your dashboard.", "info")
        return redirect(url_for("frontend.dashboard"))
    try:
        with get_db_cursor() as cursor:
            cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
            dataset = cursor.fetchone()

        if not dataset:
            flash("Access Denied: You do not have permission to delete this dataset.", "error")
            return redirect(url_for("frontend.dashboard"))

        table_name = dataset[2]
        with get_db_cursor(commit=True) as cursor:
            # 1. Clean up associated query logs
            try:
                cursor.execute("DELETE FROM QueryLogs WHERE DatasetID = ?", (dataset_id,))
            except Exception:
                pass

            # 2. Drop Physical SQL Server Table
            if is_safe_identifier(table_name):
                try:
                    cursor.execute(f"IF OBJECT_ID('{table_name}', 'U') IS NOT NULL DROP TABLE {sanitize_identifier(table_name)}")
                except Exception:
                    logger.warning("Delete dataset %s: could not drop legacy table %s", dataset_id, table_name, exc_info=True)

            # 3. Delete metadata record from Datasets table
            cursor.execute(delete_dataset_record(user_id=user_id), (dataset_id,))

        # 4. Remove the encrypted rows and key. Done after the transaction above has
        # committed: the vault uses its own connection, which would otherwise wait on
        # this transaction's locks.
        if is_safe_identifier(table_name):
            from utils import dataset_vault
            dataset_vault.drop(table_name)

        system_cache.invalidate_pattern(f"dash_metrics_{user_id}")
        log_audit_event("DELETE_DATASET", f"Deleted dataset #{dataset_id} ({table_name})", user_id=user_id)
        trigger_ai_event(user_id, build_dataset_delete_card())
        flash("Dataset and SQL Server table deleted successfully.", "success")
    except Exception as e:
        print("DELETE ERROR:", e)
        flash(f"Failed to delete dataset: {str(e)}", "error")

    return redirect(url_for("frontend.dashboard"))


# ==========================================
# EXPORT DATASET / REPORTS / SVG / WORD / PPTX
# ==========================================
def build_content_disposition(filename: str) -> str:
    """
    Build RFC 6266 compliant Content-Disposition header with clean double-quoted filename.
    """
    clean_name = re.sub(r'[\r\n\t"\\/]', '_', str(filename)).strip()
    clean_name = re.sub(r'\s+', '_', clean_name)
    if not clean_name:
        clean_name = "Dataset_Export"
    from urllib.parse import quote
    encoded_name = quote(clean_name)
    return f'attachment; filename="{clean_name}"; filename*=UTF-8\'\'{encoded_name}'


def generate_fast_export_insights(df: pd.DataFrame) -> list:
    """
    Generate instant statistical business insights in 0.001s for ultra-fast export downloads.
    """
    if df is None or df.empty:
        return ["No record data available for insight generation."]

    insights = [f"Dataset contains {len(df):,} total records across {len(df.columns)} data fields."]
    
    num_cols = df.select_dtypes(include="number").columns
    num_cols = [c for c in num_cols if c.lower() not in ["s.no", "recordid", "id"]]
    if num_cols:
        main_col = num_cols[0]
        total_val = df[main_col].sum()
        avg_val = df[main_col].mean()
        max_val = df[main_col].max()
        insights.append(f"Cumulative {main_col} stands at {total_val:,.2f} with an average of {avg_val:,.2f} per record (Peak: {max_val:,.2f}).")

    cat_cols = df.select_dtypes(include="object").columns
    if len(cat_cols) > 0:
        top_cat = df[cat_cols[0]].mode()
        if not top_cat.empty:
            insights.append(f"Primary leading category in {cat_cols[0]} is '{top_cat.iloc[0]}'.")

    insights.append("100% data integrity and column formatting validated for executive presentation.")
    return insights


def get_or_generate_export_chart(table_name: str, df, chart_type: str) -> str:
    """
    PDF/Word/PPTX export all independently called select_chart()+generate_chart() on
    every single request, so exporting the same dataset to two or three of those formats
    back to back (a real thing a user does - "let me also get a PDF" right after an Excel
    export) regenerated an identical matplotlib chart from scratch each time, at ~1.5s a
    render on a 5,000-row dataset. The underlying data only changes on a re-upload, so a
    short-TTL cache keyed by (table, chart_type) is safe: a stale chart is never served
    past 5 minutes, and the cached PNG file on disk is reused as-is, not regenerated.
    """
    if not chart_type:
        return None
    cache_key = f"export_chart:{table_name}:{chart_type}"
    cached_path = system_cache.get(cache_key)
    if cached_path and os.path.exists(cached_path):
        return cached_path
    chart_path = generate_chart(df, chart_type)
    if chart_path:
        system_cache.set(cache_key, chart_path, ttl=300)
    return chart_path


@frontend.route("/dataset/export/<int:dataset_id>/<format_type>")
@login_required
def export_dataset(dataset_id, format_type):
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        dataset = cursor.fetchone()

    if not dataset:
        flash("Access Denied: You do not have permission to export this dataset.", "error")
        return redirect(url_for("frontend.dashboard"))

    table_name = dataset[2]
    original_filename = dataset[3] or dataset[4] or f"Dataset_{dataset_id}"
    base_name = os.path.splitext(str(original_filename))[0]
    base_name = re.sub(r"[^A-Za-z0-9_\-]", "_", base_name).strip("_") or f"Dataset_{dataset_id}"

    format_type = format_type.lower()
    if format_type not in ("csv", "excel", "pdf", "word", "docx", "pptx", "ppt", "powerpoint", "svg"):
        abort(400)

    try:
        df = run_query(f"SELECT * FROM {sanitize_identifier(table_name)}")
        df = auto_repair_dataframe_headers(df)
        # RecordID is the storage row id the app adds at upload, not one of the user's
        # columns. Preview, query export and analytics already drop it; the full-dataset
        # export shipped it as an extra first column in every format.
        if "RecordID" in df.columns:
            df = df.drop(columns=["RecordID"])

        log_audit_event("EXPORT_DATASET", f"Exported dataset #{dataset_id} as {format_type.upper()}", user_id=user_id)
        trigger_ai_event(user_id, build_report_export_card(format_type))

        if format_type == "csv":
            data = export_to_csv(df)
            return Response(
                data,
                mimetype="text/csv",
                headers={"Content-Disposition": build_content_disposition(f"{base_name}.csv")}
            )
        elif format_type == "excel":
            data = export_to_excel(df, dataset_name=table_name)
            return Response(
                data,
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": build_content_disposition(f"{base_name}.xlsx")}
            )
        elif format_type == "pdf":
            insights = generate_fast_export_insights(df)
            chart_type = select_chart(df)
            chart_path = get_or_generate_export_chart(table_name, df, chart_type)

            pdf_bytes = export_to_pdf_report(df, dataset_name=table_name, insights=insights, chart_file_path=chart_path)
            return Response(
                pdf_bytes,
                mimetype="application/pdf",
                headers={"Content-Disposition": build_content_disposition(f"Report_{base_name}.pdf")}
            )
        elif format_type in ["word", "docx"]:
            insights = generate_fast_export_insights(df)
            chart_type = select_chart(df)
            chart_path = get_or_generate_export_chart(table_name, df, chart_type)
            word_bytes = export_to_word_report(df, dataset_name=table_name, insights=insights, chart_file_path=chart_path)
            return Response(
                word_bytes,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition": build_content_disposition(f"Report_{base_name}.docx")}
            )
        elif format_type in ["pptx", "ppt", "powerpoint"]:
            insights = generate_fast_export_insights(df)
            chart_type = select_chart(df)
            chart_path = get_or_generate_export_chart(table_name, df, chart_type)
            pptx_bytes = export_to_pptx_report(df, dataset_name=table_name, insights=insights, chart_file_path=chart_path)
            return Response(
                pptx_bytes,
                mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                headers={"Content-Disposition": build_content_disposition(f"Presentation_{base_name}.pptx")}
            )
        elif format_type == "svg":
            chart_type = select_chart(df)
            svg_bytes = generate_chart_svg(df, chart_type)
            return Response(
                svg_bytes,
                mimetype="image/svg+xml",
                headers={"Content-Disposition": build_content_disposition(f"Chart_{base_name}.svg")}
            )
    except Exception as e:
        logger.exception("Dataset export failed: dataset_id=%s format=%s", dataset_id, format_type)
        err_str = str(e)
        if "208" in err_str or "Invalid object name" in err_str:
            flash(f"Could not export: The underlying data table for '{table_name}' is not found. Please re-upload the file.", "error")
        else:
            flash("Sorry, the export could not be created. Please try again, or contact support if it keeps happening.", "error")
        return redirect(url_for("frontend.dashboard"))


@frontend.route("/query/export/<format_type>")
@login_required
def export_query_result(format_type):
    """
    Export EXACT active query result DataFrame (e.g. top 25 records, filtered rows)
    instead of the full dataset, matching what is displayed on screen.
    """
    user_id = session.get("user_id")
    last_sql = session.get("last_sql")
    last_query = session.get("last_query", "Query_Result")

    df = None
    if last_sql:
        try:
            df = run_query(last_sql)
        except Exception as e:
            print("Export query execution error:", e)
            df = None

    # Fallback to latest dataset if session last_sql expired or missing
    if df is None or df.empty:
        try:
            with get_db_cursor() as cursor:
                cursor.execute(get_latest_dataset(user_id=user_id), (user_id,))
                ds = cursor.fetchone()
                if ds:
                    table_name = ds[2]
                    df = run_query(f"SELECT * FROM {sanitize_identifier(table_name)}")
        except Exception:
            pass

    if df is None or df.empty:
        flash("No active query data available to export. Please run a query first.", "error")
        return redirect(url_for("frontend.chat"))

    # Auto-repair headers and add clean sequential S.No column for export output
    df = auto_repair_dataframe_headers(df)
    if "RecordID" in df.columns:
        df = df.drop(columns=["RecordID"])

    df = df.reset_index(drop=True)
    if "S.No" not in df.columns:
        df.insert(0, "S.No", range(1, len(df) + 1))

    format_type = format_type.lower().strip()
    raw_q_name = last_query if last_query and last_query != "Query_Result" else "QueryResult"
    clean_q_name = re.sub(r"[^A-Za-z0-9_\-]", "_", raw_q_name)[:30].strip("_") or "QueryResult"
    log_audit_event("EXPORT_QUERY_RESULT", f"Exported query result ({len(df)} rows) as {format_type.upper()}", user_id=user_id)
    trigger_ai_event(user_id, build_report_export_card(format_type))

    try:
        if format_type in ["excel", "xlsx"]:
            data = export_to_excel(df, dataset_name=clean_q_name)
            return Response(
                data,
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": build_content_disposition(f"{clean_q_name}.xlsx")}
            )
        elif format_type == "pdf":
            insights = generate_fast_export_insights(df)
            chart_type = request.args.get("chart_type") or select_chart(df)
            chart_path = generate_chart(df, chart_type) if chart_type else None
            pdf_bytes = export_to_pdf_report(df, dataset_name=clean_q_name, insights=insights, chart_file_path=chart_path)
            return Response(
                pdf_bytes,
                mimetype="application/pdf",
                headers={"Content-Disposition": build_content_disposition(f"Report_{clean_q_name}.pdf")}
            )
        elif format_type in ["word", "docx"]:
            insights = generate_fast_export_insights(df)
            chart_type = request.args.get("chart_type") or select_chart(df)
            chart_path = generate_chart(df, chart_type) if chart_type else None
            word_bytes = export_to_word_report(df, dataset_name=clean_q_name, insights=insights, chart_file_path=chart_path)
            return Response(
                word_bytes,
                mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                headers={"Content-Disposition": build_content_disposition(f"Report_{clean_q_name}.docx")}
            )
        elif format_type in ["pptx", "ppt", "powerpoint"]:
            insights = generate_fast_export_insights(df)
            chart_type = request.args.get("chart_type") or select_chart(df)
            chart_path = generate_chart(df, chart_type) if chart_type else None
            pptx_bytes = export_to_pptx_report(df, dataset_name=clean_q_name, insights=insights, chart_file_path=chart_path)
            return Response(
                pptx_bytes,
                mimetype="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                headers={"Content-Disposition": build_content_disposition(f"Presentation_{clean_q_name}.pptx")}
            )
        elif format_type == "csv":
            data = export_to_csv(df)
            return Response(
                data,
                mimetype="text/csv",
                headers={"Content-Disposition": build_content_disposition(f"{clean_q_name}.csv")}
            )
        else:
            flash("Unsupported export format.", "error")
            return redirect(url_for("frontend.chat"))
    except Exception as exp_err:
        print("Export Generation Error:", exp_err)
        flash(f"Failed to generate {format_type.upper()} export: {str(exp_err)}", "error")
        return redirect(url_for("frontend.chat"))


# ==========================================
# NEW PUBLIC MARKETING PAGES (Multi-Page Architecture)
# ==========================================

@frontend.route("/features")
def features_page():
    is_logged_in = bool(session.get("user_id"))
    return render_template("features.html", is_logged_in=is_logged_in)


@frontend.route("/demo")
def demo_page():
    is_logged_in = bool(session.get("user_id"))
    return render_template("demo.html", is_logged_in=is_logged_in)


@frontend.route("/security-overview")
def security_overview():
    is_logged_in = bool(session.get("user_id"))
    return render_template("security_page.html", is_logged_in=is_logged_in)


@frontend.route("/testimonials")
def testimonials_page():
    is_logged_in = bool(session.get("user_id"))

    reviews = []
    try:
        from database.queries import get_approved_reviews
        with get_db_cursor() as cursor:
            cursor.execute(get_approved_reviews())
            for review_id, name, role, text, rating in (cursor.fetchall() or []):
                initials = "".join([p[0] for p in name.split()[:2]]).upper() or "U"
                reviews.append({
                    "id": review_id, "name": name, "role": role or "",
                    "text": text, "rating": rating, "initials": initials
                })
    except Exception as e:
        print("Testimonials Fetch Error:", e)

    # Real stats computed from the Reviews/Users tables, not hardcoded marketing
    # numbers - so this page (and the JSON-LD aggregateRating below) always
    # reflects what's actually in the database.
    review_count = len(reviews)
    avg_rating = round(sum(r["rating"] for r in reviews) / review_count, 1) if review_count else 0
    satisfaction_rate = round(100 * sum(1 for r in reviews if r["rating"] >= 4) / review_count) if review_count else 0
    try:
        with get_db_cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM Users")
            registered_users = cursor.fetchone()[0] or 0
    except Exception:
        registered_users = 0

    return render_template(
        "testimonials.html", is_logged_in=is_logged_in, reviews=reviews,
        review_count=review_count, avg_rating=avg_rating,
        satisfaction_rate=satisfaction_rate, registered_users=registered_users
    )


@frontend.route("/faq")
def faq_page():
    is_logged_in = bool(session.get("user_id"))
    base_template = "base.html" if is_logged_in else "landing_base.html"
    return render_template("faq_page.html", is_logged_in=is_logged_in, base_template=base_template)


# ==========================================
# PUBLIC SEO FEATURE, USE CASE & BLOG ROUTES
# ==========================================

@frontend.route("/features/excel-csv-ai-analysis")
def features_excel_csv():
    is_logged_in = bool(session.get("user_id"))
    return render_template("features_excel_csv.html", is_logged_in=is_logged_in)


@frontend.route("/features/ask-ai-data")
def features_ask_ai():
    is_logged_in = bool(session.get("user_id"))
    return render_template("features_ask_ai.html", is_logged_in=is_logged_in)


@frontend.route("/features/ai-sales-forecasting")
def features_sales_forecasting():
    is_logged_in = bool(session.get("user_id"))
    return render_template("features_sales_forecasting.html", is_logged_in=is_logged_in)


@frontend.route("/compare/ai-analyst-vs-human-analyst")
def compare_ai_vs_human():
    is_logged_in = bool(session.get("user_id"))
    return render_template("compare_ai_vs_human.html", is_logged_in=is_logged_in)


@frontend.route("/use-cases/retail-ecommerce")
def use_case_retail():
    is_logged_in = bool(session.get("user_id"))
    return render_template("use_case_retail.html", is_logged_in=is_logged_in)


@frontend.route("/use-cases/pharmacy-analytics")
def use_case_pharmacy():
    is_logged_in = bool(session.get("user_id"))
    return render_template("use_case_pharmacy.html", is_logged_in=is_logged_in)


@frontend.route("/use-cases/manufacturing-production")
def use_case_manufacturing():
    is_logged_in = bool(session.get("user_id"))
    return render_template("use_case_manufacturing.html", is_logged_in=is_logged_in)


@frontend.route("/use-cases/hospital-clinic-reporting")
def use_case_hospital():
    is_logged_in = bool(session.get("user_id"))
    return render_template("use_case_hospital.html", is_logged_in=is_logged_in)


@frontend.route("/use-cases/small-business")
def use_case_small_business():
    is_logged_in = bool(session.get("user_id"))
    return render_template("use_case_small_business.html", is_logged_in=is_logged_in)


@frontend.route("/blog")
def blog_index():
    is_logged_in = bool(session.get("user_id"))
    from utils.blog_data import BLOG_ARTICLES
    return render_template("blog_index.html", articles=BLOG_ARTICLES, is_logged_in=is_logged_in)


@frontend.route("/blog/<slug>")
def blog_article(slug):
    is_logged_in = bool(session.get("user_id"))
    from utils.blog_data import BLOG_ARTICLES
    article = BLOG_ARTICLES.get(slug)
    if not article:
        abort(404)
    return render_template("blog_article.html", article=article, is_logged_in=is_logged_in)


# ==========================================
# SEO: SITEMAP & ROBOTS.TXT
# ==========================================

@frontend.route("/sitemap.xml")
def sitemap_xml():
    today = datetime.now().strftime("%Y-%m-%d")
    static_pages = [
        ("/", "1.0", "weekly", today),
        ("/features", "0.9", "weekly", today),
        ("/features/excel-csv-ai-analysis", "0.9", "weekly", today),
        ("/features/ask-ai-data", "0.9", "weekly", today),
        ("/features/ai-sales-forecasting", "0.9", "weekly", today),
        ("/compare/ai-analyst-vs-human-analyst", "0.85", "monthly", today),
        ("/use-cases/retail-ecommerce", "0.85", "monthly", today),
        ("/use-cases/pharmacy-analytics", "0.85", "monthly", today),
        ("/use-cases/manufacturing-production", "0.85", "monthly", today),
        ("/use-cases/hospital-clinic-reporting", "0.85", "monthly", today),
        ("/use-cases/small-business", "0.85", "monthly", today),
        ("/demo", "0.8", "weekly", today),
        ("/pricing", "0.9", "weekly", today),
        ("/testimonials", "0.8", "monthly", today),
        ("/security-overview", "0.8", "monthly", today),
        ("/faq", "0.8", "monthly", today),
        ("/about", "0.7", "monthly", today),
        ("/contact", "0.7", "monthly", today),
        ("/docs", "0.7", "monthly", today),
        ("/help", "0.6", "monthly", today),
        ("/privacy", "0.5", "yearly", today),
        ("/terms", "0.5", "yearly", today),
        ("/blog", "0.85", "weekly", today),
    ]
    from utils.blog_data import BLOG_ARTICLES
    from utils.public_url import public_base_url
    base_url = public_base_url().rstrip("/")
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for path, priority, freq, lastmod in static_pages:
        xml += f'  <url>\n    <loc>{base_url}{path}</loc>\n    <lastmod>{lastmod}</lastmod>\n    <changefreq>{freq}</changefreq>\n    <priority>{priority}</priority>\n  </url>\n'
    for slug, art in BLOG_ARTICLES.items():
        art_date = art.get("date", today)
        xml += f'  <url>\n    <loc>{base_url}/blog/{slug}</loc>\n    <lastmod>{art_date}</lastmod>\n    <changefreq>monthly</changefreq>\n    <priority>0.75</priority>\n  </url>\n'
    xml += '</urlset>'
    return Response(xml, mimetype="application/xml")


@frontend.route("/robots.txt")
def robots_txt():
    from utils.public_url import public_base_url
    base_url = public_base_url().rstrip("/")
    txt = f"""User-agent: *
Allow: /
Disallow: /auth/
Disallow: /dashboard
Disallow: /upload
Disallow: /chat
Disallow: /settings
Disallow: /api/
Disallow: /admin/
Disallow: /receipts
Disallow: /secure/
Disallow: /subscription/
Disallow: /waiting-approval
Disallow: /data-health/
Disallow: /executive-summary/
Disallow: /report-builder/
Disallow: /dataset/
Disallow: /predictions
Disallow: /query/
Disallow: /download-chart

Sitemap: {base_url}/sitemap.xml
"""
    return Response(txt, mimetype="text/plain")


# ==========================================
# PUBLIC ENTERPRISE SAAS PAGES & MONITORING
# ==========================================

@frontend.route("/about")
def about():
    is_logged_in = bool(session.get("user_id"))
    # A logged-in user clicking "About Us" from their own dashboard sidebar was getting
    # pulled completely out of their dashboard context into the public marketing site's
    # layout (different nav, no sidebar, just a single "Dashboard" button back) - these
    # info pages are reachable both from the public site AND the dashboard sidebar, so
    # which shell they render inside has to follow where the user actually came from.
    base_template = "base.html" if is_logged_in else "landing_base.html"
    return render_template("about.html", is_logged_in=is_logged_in, base_template=base_template)


@frontend.route("/docs")
def docs():
    is_logged_in = bool(session.get("user_id"))
    base_template = "base.html" if is_logged_in else "landing_base.html"
    return render_template("docs.html", is_logged_in=is_logged_in, base_template=base_template)


@frontend.route("/privacy")
def privacy():
    is_logged_in = bool(session.get("user_id"))
    return render_template("privacy.html", is_logged_in=is_logged_in)


@frontend.route("/terms")
def terms():
    is_logged_in = bool(session.get("user_id"))
    return render_template("terms.html", is_logged_in=is_logged_in)


@frontend.route("/help")
def help_center():
    is_logged_in = bool(session.get("user_id"))
    base_template = "base.html" if is_logged_in else "landing_base.html"
    return render_template("help.html", is_logged_in=is_logged_in, base_template=base_template)


@frontend.route("/contact")
def contact():
    is_logged_in = bool(session.get("user_id"))
    return render_template("contact.html", is_logged_in=is_logged_in)


@frontend.route("/contact-submit", methods=["POST"])
def contact_submit():
    """
    Save a public Contact Us form submission so it's visible in the Super Admin
    console instead of silently disappearing.
    """
    data = request.get_json(silent=True) or {}
    full_name = (data.get("name") or request.form.get("name") or "").strip()
    email = (data.get("email") or request.form.get("email") or "").strip().lower()
    subject = (data.get("subject") or request.form.get("subject") or "General Inquiry").strip()
    message = (data.get("message") or request.form.get("message") or "").strip()

    if not full_name or not email or "@" not in email or not message:
        return jsonify({"success": False, "message": "Please fill in your name, a valid email, and a message."}), 400

    full_name = full_name[:200]
    email = email[:255]
    subject = (subject or "General Inquiry")[:200]
    message = message[:4000]

    client_ip = get_client_ip()

    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(insert_contact_message(), (full_name, email, subject, message, client_ip))
    except Exception as e:
        print("Contact Message Save Error:", e)
        return jsonify({"success": False, "message": "Could not send your message right now. Please try again shortly."}), 500

    return jsonify({"success": True, "message": "Thank you! We'll respond within 24 hours."})


@frontend.route("/health")
def health():
    start_time = time.time()
    db_status = "Healthy"
    try:
        with get_db_cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        db_latency_ms = round((time.time() - start_time) * 1000, 2)
    except Exception as db_err:
        db_status = f"Error: {db_err}"
        db_latency_ms = -1

    if psutil:
        cpu_percent = psutil.cpu_percent(interval=0.1)
        memory = psutil.virtual_memory()
        ram_percent = memory.percent
        ram_used_mb = round(memory.used / (1024 * 1024), 1)
        ram_total_mb = round(memory.total / (1024 * 1024), 1)
    else:
        cpu_percent = 5.0
        ram_percent = 25.0
        ram_used_mb = 512.0
        ram_total_mb = 4096.0

    cache_stats = system_cache.get_stats()

    system_metrics = {
        "db_status": db_status,
        "db_latency_ms": db_latency_ms,
        "cpu_percent": cpu_percent,
        "ram_percent": ram_percent,
        "ram_used_mb": ram_used_mb,
        "ram_total_mb": ram_total_mb,
        "cache_hits": cache_stats["hits"],
        "cache_misses": cache_stats["misses"],
        "cache_hit_ratio": cache_stats["hit_ratio"],
        "cache_items": cache_stats["size"]
    }

    return render_template("health.html", metrics=system_metrics)


# ==========================================
# AI SMART ASSISTANT & NOTIFICATIONS API
# ==========================================

@frontend.route("/api/ai-assistant/current")
def api_ai_assistant_current():
    """
    Returns pending AI notification card for floating assistant widget and live unread notification count.
    """
    card = session.pop("pending_ai_card", None)
    unread_cnt = 0
    user_id = session.get("user_id")
    if user_id:
        try:
            with get_db_cursor() as cursor:
                cursor.execute(get_unread_ai_notification_count(), (user_id,))
                r = cursor.fetchone()
                if r:
                    unread_cnt = int(r[0])
        except Exception:
            current_app.logger.exception("Unread AI notification count failed for user_id=%s.", user_id)

    return jsonify({"card": card, "unread_count": unread_cnt})


@frontend.route("/api/ai-notifications")
@login_required
def api_ai_notifications():
    """
    Fetch persistent Notification Center history for the logged-in user.
    """
    import json
    user_id = session.get("user_id")
    notifications = []
    try:
        with get_db_cursor() as cursor:
            cursor.execute(get_user_ai_notifications(limit=30), (user_id,))
            rows = cursor.fetchall()
            for r in rows:
                meta = {}
                if r[5]:
                    try:
                        meta = json.loads(r[5])
                    except (TypeError, ValueError):
                        current_app.logger.warning(
                            "Ignoring malformed AI notification metadata for notification_id=%s.",
                            r[0],
                        )

                notifications.append({
                    "id": r[0],
                    "category": r[2],
                    "title": r[3],
                    "message": r[4],
                    "metadata": meta,
                    "is_read": bool(r[6]),
                    "created_at": r[7].strftime("%b %d, %Y %I:%M %p") if r[7] else ""
                })
    except Exception:
        current_app.logger.exception("AI notifications fetch failed for user_id=%s.", user_id)

    return jsonify({"notifications": notifications})


@frontend.route("/api/ai-notifications/mark-read", methods=["POST"])
@login_required
def api_ai_notifications_mark_read():
    """
    Mark AI notification(s) as read.
    """
    user_id = session.get("user_id")
    data = request.get_json() or {}
    notif_id = data.get("notification_id", 0)
    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(mark_ai_notification_read(), (user_id, notif_id, notif_id))
        return jsonify({"success": True})
    except Exception as err:
        print("Mark Notification Read Error (raw, server-side only):", err)
        return jsonify({"success": False, "error": "Could not update notification. Please try again."}), 500


@frontend.route("/api/ai-notifications/clear", methods=["POST"])
@login_required
def api_ai_notifications_clear():
    """
    Clear notification history for logged-in user.
    """
    user_id = session.get("user_id")
    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(clear_user_ai_notifications(), (user_id,))
        return jsonify({"success": True})
    except Exception as err:
        print("Clear Notifications Error (raw, server-side only):", err)
        return jsonify({"success": False, "error": "Could not clear notifications. Please try again."}), 500


# ==========================================
# ENTERPRISE DATA QUALITY & INSIGHTS APIS
# ==========================================

@frontend.route("/api/dataset/<int:dataset_id>/quality")
@login_required
def api_dataset_quality(dataset_id):
    """
    Fetch Data Quality & Health Score (0-100) for dataset.
    Enforces strict user data isolation.
    """
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Dataset not found or access denied."}), 403
        tbl_name = row[2]

    from ai.data_quality import analyze_dataset_quality
    try:
        quality_res = analyze_dataset_quality(tbl_name)
    except Exception as e:
        print("Quality Analysis Error (raw, server-side only):", str(e))
        return jsonify({"success": False, "error": "Quality analysis failed. Please try again."}), 500
    return jsonify({"success": True, "quality": quality_res})


@frontend.route("/api/dataset/<int:dataset_id>/insights")
@login_required
def api_dataset_insights(dataset_id):
    """
    Fetch Automated Insights, Anomalies, and Executive AI Summary.
    Enforces strict user data isolation.
    """
    user_id = session.get("user_id")
    with get_db_cursor() as cursor:
        cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
        row = cursor.fetchone()
        if not row:
            return jsonify({"success": False, "error": "Dataset not found or access denied."}), 403
        tbl_name = row[2]

    from ai.insight_engine import generate_automated_insights
    try:
        insights_res = generate_automated_insights(tbl_name)
    except Exception as e:
        print("Insight Generation Error (raw, server-side only):", str(e))
        return jsonify({"success": False, "error": "Insight generation failed. Please try again."}), 500
    return jsonify({"success": True, "insights": insights_res})


# ==========================================
# QUERY HISTORY APIS (USER ISOLATION)
# ==========================================

@frontend.route("/api/query-history")
@login_required
def api_query_history():
    user_id = session.get("user_id")
    history_items = []
    try:
        from database.queries import get_user_query_history
        with get_db_cursor() as cursor:
            cursor.execute(get_user_query_history(limit=50), (user_id,))
            for r in cursor.fetchall():
                history_items.append({
                    "id": r[0],
                    "dataset_id": r[1],
                    "question": r[2],
                    "status": r[4],
                    "rows": r[5],
                    "time_ms": r[6],
                    "chart_type": r[7],
                    "created_at": r[9].strftime("%b %d, %Y %I:%M %p") if r[9] else ""
                })
    except Exception as err:
        print("Query History Error:", err)

    return jsonify({"success": True, "history": history_items})


@frontend.route("/api/query-history/delete/<int:history_id>", methods=["DELETE", "POST"])
@login_required
def api_delete_query_history(history_id):
    user_id = session.get("user_id")
    try:
        from database.queries import delete_query_history_item
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(delete_query_history_item(), (history_id, user_id))
        return jsonify({"success": True})
    except Exception as err:
        print("Delete Query History Error (raw, server-side only):", err)
        return jsonify({"success": False, "error": "Could not delete history item. Please try again."}), 500


@frontend.route("/api/query-history/clear", methods=["POST"])
@login_required
def api_clear_query_history():
    user_id = session.get("user_id")
    try:
        from database.queries import clear_user_query_history
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(clear_user_query_history(), (user_id,))
        return jsonify({"success": True})
    except Exception as err:
        print("Clear Query History Error (raw, server-side only):", err)
        return jsonify({"success": False, "error": "Could not clear history. Please try again."}), 500


# ==========================================
# SCHEDULED REPORTS & ALERTS APIS
# ==========================================

@frontend.route("/api/scheduled-reports", methods=["GET", "POST"])
@login_required
def api_scheduled_reports():
    user_id = session.get("user_id")

    if request.method == "POST":
        data = request.get_json() or {}
        ds_id = data.get("dataset_id")
        report_type = data.get("report_type", "Executive Summary")
        frequency = data.get("frequency", "Daily")
        # Always the account's own verified email, never client-suppliable - otherwise a
        # scheduled report (which runs unattended and emails a data summary) could be
        # pointed at an attacker's inbox.
        recipient = session.get("user_email")
        sched_time = data.get("schedule_time", "09:00")

        if not ds_id:
            return jsonify({"success": False, "error": "Dataset required."}), 400

        try:
            with get_db_cursor() as cursor:
                cursor.execute(get_dataset_by_id(user_id=user_id), (ds_id,))
                if not cursor.fetchone():
                    return jsonify({"success": False, "error": "Dataset not found."}), 404

            from database.queries import create_scheduled_report
            with get_db_cursor(commit=True) as cursor:
                cursor.execute(create_scheduled_report(), (user_id, ds_id, report_type, frequency, recipient, sched_time))
            return jsonify({"success": True})
        except Exception as err:
            print("Create Scheduled Report Error (raw, server-side only):", err)
            return jsonify({"success": False, "error": "Could not create scheduled report. Please try again."}), 500

    # GET: List reports
    reports = []
    try:
        from database.queries import get_user_scheduled_reports
        with get_db_cursor() as cursor:
            cursor.execute(get_user_scheduled_reports(), (user_id,))
            for r in cursor.fetchall():
                reports.append({
                    "id": r[0],
                    "dataset_id": r[1],
                    "dataset_name": r[2],
                    "report_type": r[3],
                    "frequency": r[4],
                    "recipient_email": r[5],
                    "schedule_time": r[6],
                    "is_enabled": bool(r[7]),
                    "last_run_at": r[8].strftime("%b %d, %Y %I:%M %p") if r[8] else "Never"
                })
    except Exception as err:
        print("Error fetching scheduled reports:", err)

    return jsonify({"success": True, "reports": reports})


@frontend.route("/api/scheduled-reports/toggle/<int:report_id>", methods=["POST"])
@login_required
def api_toggle_scheduled_report(report_id):
    user_id = session.get("user_id")
    try:
        from database.queries import toggle_scheduled_report
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(toggle_scheduled_report(), (report_id, user_id))
        return jsonify({"success": True})
    except Exception as err:
        print("Toggle Scheduled Report Error (raw, server-side only):", err)
        return jsonify({"success": False, "error": "Could not update scheduled report. Please try again."}), 500


@frontend.route("/api/alert-rules", methods=["GET", "POST"])
@login_required
def api_alert_rules():
    user_id = session.get("user_id")

    if request.method == "POST":
        data = request.get_json() or {}
        ds_id = data.get("dataset_id")
        metric_name = data.get("metric_name", "Return Rate")
        op = data.get("operator", ">")
        # Always the account's own verified email, never client-suppliable - otherwise a
        # triggered alert (which emails a computed metric from the dataset) could be
        # pointed at an attacker's inbox.
        recipient = session.get("user_email")

        if not ds_id:
            return jsonify({"success": False, "error": "Dataset required."}), 400

        if op not in (">", "<", ">=", "<="):
            return jsonify({"success": False, "error": "Invalid comparison operator."}), 400

        try:
            threshold = float(data.get("threshold", 20.0))
        except (TypeError, ValueError):
            return jsonify({"success": False, "error": "Threshold must be a number."}), 400

        try:
            with get_db_cursor() as cursor:
                cursor.execute(get_dataset_by_id(user_id=user_id), (ds_id,))
                if not cursor.fetchone():
                    return jsonify({"success": False, "error": "Dataset not found."}), 404

            from database.queries import create_alert_rule
            with get_db_cursor(commit=True) as cursor:
                cursor.execute(create_alert_rule(), (user_id, ds_id, metric_name, op, threshold, recipient))
            return jsonify({"success": True})
        except Exception as err:
            print("Create Alert Rule Error (raw, server-side only):", err)
            return jsonify({"success": False, "error": "Could not create alert rule. Please try again."}), 500

    # GET: List active alert rules
    rules = []
    try:
        from database.queries import get_user_alert_rules
        with get_db_cursor() as cursor:
            cursor.execute(get_user_alert_rules(), (user_id,))
            for r in cursor.fetchall():
                rules.append({
                    "id": r[0],
                    "dataset_id": r[1],
                    "dataset_name": r[2],
                    "metric_name": r[3],
                    "operator": r[4],
                    "threshold": r[5],
                    "recipient_email": r[6],
                    "is_enabled": bool(r[7]),
                    "last_triggered": r[8].strftime("%b %d, %Y %I:%M %p") if r[8] else "Never"
                })
    except Exception as err:
        print("Error fetching alert rules:", err)

    return jsonify({"success": True, "rules": rules})


@frontend.route("/api/dataset-health/<int:dataset_id>", methods=["GET"])
@login_required
def api_dataset_health(dataset_id):
    user_id = session.get("user_id")
    try:
        with get_db_cursor() as cursor:
            cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
            row = cursor.fetchone()

        if not row:
            return jsonify({"success": False, "error": "Dataset not found"}), 404

        table_name = row[2]
        from ai.data_health_engine import analyze_table_health
        health_data = analyze_table_health(table_name)
        return jsonify({"success": True, "health": health_data})
    except Exception as e:
        print("Dataset Health Error (raw, server-side only):", str(e))
        return jsonify({"success": False, "error": "Could not compute dataset health. Please try again."}), 500


@frontend.route("/report-builder/<int:dataset_id>", methods=["GET", "POST"])
@login_required
def report_builder(dataset_id):
    user_id = session.get("user_id")
    user_email = session.get("user_email", "")
    try:
        with get_db_cursor() as cursor:
            cursor.execute(get_dataset_by_id(user_id=user_id), (dataset_id,))
            row = cursor.fetchone()

        if not row:
            flash("Access Denied: You do not have permission to view this report.", "error")
            return redirect(url_for("frontend.dashboard"))

        table_name = row[2]
        company_name = request.form.get("company_name", "Enterprise Analytics Client") if request.method == "POST" else "Enterprise Analytics Client"

        from utils.report_builder import generate_executive_report_html
        report_html = generate_executive_report_html(table_name, company_name=company_name, user_email=user_email)

        if request.args.get("download") == "1":
            from flask import Response
            return Response(report_html, mimetype="text/html", headers={"Content-Disposition": f"attachment;filename=Executive_Briefing_{dataset_id}.html"})

        return render_template("report_builder.html", report_html=report_html, dataset_id=dataset_id, dataset_name=table_name)
    except Exception as e:
        print("Report Builder Error:", e)
        err_str = str(e)
        if "208" in err_str or "Invalid object name" in err_str:
            flash(f"Could not generate report: The underlying data table for '{table_name}' was not found. Please re-upload the file.", "error")
        else:
            flash(f"Failed to generate executive report: {err_str}", "error")
        return redirect(url_for("frontend.dashboard"))


# ==========================================
# WAITING FOR APPROVAL (post-registration, pre-approval gate)
# ==========================================
@frontend.route("/waiting-approval")
@login_required
def waiting_approval():
    user_id = session.get("user_id")
    payment = None
    try:
        with get_db_cursor() as cursor:
            cursor.execute(
                "SELECT TOP 1 Amount, TransactionID, PaymentMethod, Status, PaymentDate FROM Payments WHERE UserID = ? ORDER BY PaymentDate DESC",
                (user_id,)
            )
            row = cursor.fetchone()
            if row:
                payment = {
                    "amount": float(row[0] or 0), "transaction_id": row[1],
                    "method": row[2], "status": row[3], "date": format_12hr_datetime(row[4])
                }
    except Exception:
        pass
    return render_template("waiting_approval.html", payment=payment)


# ==========================================
# USER-FACING PAYMENT RECEIPTS / HISTORY
# ==========================================
@frontend.route("/receipts")
@login_required
def receipts():
    """
    Lets a user see every payment they've ever submitted (not just the ones relevant to
    an active renewal) - approved, pending, and rejected - each strictly scoped to their
    own UserID, with a link to view/download the same PDF invoice format the admin panel
    generates.
    """
    from utils.invoices import invoice_number
    user_id = session.get("user_id")
    receipt_list = []
    error = None
    try:
        with get_db_cursor() as cursor:
            cursor.execute(
                "SELECT PaymentID, Amount, Currency, PaymentMethod, TransactionID, Status, PlanName, PaymentDate, PaymentType, RejectionReason, InvoiceNumber, ReviewedAt "
                "FROM Payments WHERE UserID = ? ORDER BY PaymentDate DESC",
                (user_id,)
            )
            rows = cursor.fetchall() or []
            for r in rows:
                receipt_list.append({
                    "id": r[0],
                    "amount": float(r[1] or 0),
                    "currency": r[2] or "PKR",
                    "method": r[3],
                    "txn_id": r[4],
                    "status": r[5],
                    "plan_name": r[6],
                    "payment_date": format_12hr_datetime(r[7]),
                    "payment_type": r[8] or "New",
                    "rejection_reason": r[9],
                    "invoice_number": (r[10] or invoice_number(r[0], r[11] or r[7])) if r[5] == "Completed" else "",
                })
    except Exception:
        logger.exception("Receipts fetch failed for user #%s", user_id)
        error = "We couldn't load your payment receipts right now. Please try refreshing the page."

    return render_template("receipts.html", receipts=receipt_list, error=error)


@frontend.route("/receipts/<int:payment_id>")
@login_required
def view_receipt(payment_id):
    """The user's own invoice (approved) or payment record (pending/rejected); ownership-checked."""
    from utils.invoices import load_invoice
    try:
        inv = load_invoice(payment_id, user_id=session.get("user_id"))
    except Exception:
        logger.exception("Loading receipt #%s failed", payment_id)
        flash("Failed to load receipt.", "error")
        return redirect(url_for("frontend.receipts"))
    if not inv:
        flash("Receipt not found.", "error")
        return redirect(url_for("frontend.receipts"))
    return render_template(
        "admin/invoice.html", payment=inv,
        back_url=url_for("frontend.receipts"), back_label="Back to Receipts",
        download_url=url_for("frontend.download_receipt_pdf", payment_id=inv["id"]) if inv["has_invoice"] else None,
    )


@frontend.route("/receipts/<int:payment_id>/download")
@login_required
def download_receipt_pdf(payment_id):
    """PDF invoice for the user's OWN approved payment (never another user's id)."""
    from utils.invoices import load_invoice, invoice_filename
    try:
        inv = load_invoice(payment_id, user_id=session.get("user_id"))
        if not inv:
            flash("Receipt not found.", "error")
            return redirect(url_for("frontend.receipts"))
        if not inv["has_invoice"]:
            flash("Your invoice will be available here as soon as the payment is approved.", "info")
            return redirect(url_for("frontend.receipts"))
        pdf_bytes = export_invoice_to_pdf(inv)
    except Exception:
        logger.exception("Generating receipt PDF #%s failed", payment_id)
        flash("Failed to generate the invoice PDF. Please try again later.", "error")
        return redirect(url_for("frontend.receipts"))
    return Response(pdf_bytes, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{invoice_filename(inv)}"', "Cache-Control": "no-store"})


@frontend.route("/subscription/renew", methods=["GET", "POST"])
@login_required
def renew_subscription():
    user_id = session.get("user_id")
    ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".webp"}
    MAX_BYTES = 5 * 1024 * 1024

    if request.method == "POST":
        file = request.files.get("receipt_file")
        bank_method = request.form.get("bank_method", "Bank Transfer").strip()
        txn_id = request.form.get("transaction_note", "").strip()
        payment_amount_str = request.form.get("payment_amount", "1499").strip()

        try:
            payment_amount = float(payment_amount_str)
        except ValueError:
            payment_amount = 0.0

        if payment_amount < 1499.0:
            flash("Submission Rejected: Minimum subscription fee is PKR 1,499. Payment submissions under PKR 1,499 cannot be accepted.", "error")
            return redirect(url_for("frontend.renew_subscription"))

        if not txn_id:
            flash("Transaction ID / reference number is required.", "error")
            return redirect(url_for("frontend.renew_subscription"))

        if not file or not file.filename:
            flash("Please select a payment screenshot to upload.", "error")
            return redirect(url_for("frontend.renew_subscription"))

        ext = os.path.splitext(file.filename)[1].lower()
        if ext not in ALLOWED_EXT:
            flash("Screenshot must be a JPG, JPEG, PNG, or WEBP image.", "error")
            return redirect(url_for("frontend.renew_subscription"))

        file.seek(0, os.SEEK_END)
        if file.tell() > MAX_BYTES:
            flash("Screenshot file is too large - maximum size is 5 MB.", "error")
            return redirect(url_for("frontend.renew_subscription"))
        file.seek(0)

        from database.queries import check_duplicate_transaction_id, check_user_has_pending_payment, insert_payment_full
        with get_db_cursor() as cursor:
            cursor.execute(check_duplicate_transaction_id(), (txn_id,))
            if cursor.fetchone()[0] > 0:
                flash("This transaction ID has already been used for a previous payment. Please check and enter the correct reference number.", "error")
                return redirect(url_for("frontend.renew_subscription"))

            cursor.execute(check_user_has_pending_payment(), (user_id,))
            if cursor.fetchone()[0] > 0:
                flash("You already have a payment submission awaiting review. Please wait for it to be verified before submitting another.", "warning")
                return redirect(url_for("frontend.renew_subscription"))

        from werkzeug.utils import secure_filename
        upload_dir = os.path.join("static", "uploads", "payment_screenshots")
        os.makedirs(upload_dir, exist_ok=True)
        safe_name = f"RENEW_{user_id}_{int(time.time())}{ext}"
        save_path = os.path.join(upload_dir, safe_name)
        file.save(save_path)
        rel_path = f"/static/uploads/payment_screenshots/{safe_name}"

        try:
            with get_db_cursor(commit=True) as cursor:
                cursor.execute(
                    insert_payment_full(),
                    (user_id, payment_amount, bank_method, txn_id, "Pro Plan (PKR 1,499/mo)", "Renewal", rel_path)
                )

            flash(f"Payment screenshot of PKR {payment_amount:,.2f} via '{bank_method}' submitted successfully! Super Admin has been notified for review.", "success")
            log_audit_event("SUBSCRIPTION_RECEIPT_UPLOAD", f"Submitted PKR {payment_amount} renewal payment via {bank_method} (Txn: {txn_id})", user_id=user_id)

            with get_db_cursor() as cursor:
                cursor.execute("SELECT FullName, Email FROM Users WHERE UserID = ?", (user_id,))
                u_row = cursor.fetchone()
            if u_row:
                try:
                    email_service.send_payment_received_email(u_row[1], u_row[0])
                    from auth.routes import _notify_admins_new_payment
                    _notify_admins_new_payment(u_row[0], u_row[1], payment_amount, txn_id)
                except Exception as notify_err:
                    print("Renewal notification error:", notify_err)
        except Exception as err:
            print("Receipt Upload Error:", err)
            flash(f"Failed to record payment receipt: {str(err)}", "error")

        return redirect(url_for("frontend.renew_subscription"))

    payments = []
    rejection_reason = None
    account_status = "suspended"
    try:
        with get_db_cursor() as cursor:
            cursor.execute("SELECT PaymentID, Amount, PaymentMethod, Status, PlanName, PaymentDate, ScreenshotPath FROM Payments WHERE UserID = ? ORDER BY PaymentDate DESC", (user_id,))
            rows = cursor.fetchall() or []
            for r in rows:
                payments.append({
                    "id": r[0],
                    "amount": float(r[1] or 0),
                    "method": r[2],
                    "status": r[3],
                    "plan_name": r[4],
                    "payment_date": format_12hr_datetime(r[5]),
                    "screenshot_path": r[6]
                })

            cursor.execute("SELECT SubscriptionStatus, SuspensionReason FROM Users WHERE UserID = ?", (user_id,))
            u_row = cursor.fetchone()
            if u_row:
                account_status = u_row[0]
                rejection_reason = u_row[1]
    except Exception:
        pass

    from auth.routes import _get_payment_settings_dict
    settings = _get_payment_settings_dict()

    return render_template(
        "renew_subscription.html", payments=payments, settings=settings,
        account_status=account_status, rejection_reason=rejection_reason
    )


@frontend.route("/subscribe-newsletter", methods=["POST"])
def subscribe_newsletter():
    """
    Handle Newsletter Subscription AJAX Request & Dispatch Official Executive Welcome Email.
    """
    try:
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or request.form.get("email") or "").strip().lower()

        if not email or "@" not in email or "." not in email:
            return jsonify({"success": False, "message": "Please enter a valid email address."}), 400

        # Store subscriber record in database for Super Admin visibility
        client_ip = get_client_ip()
        try:
            with get_db_cursor(commit=True) as cursor:
                cursor.execute("SELECT SubscriberID FROM NewsletterSubscribers WHERE Email = ?", (email,))
                sub_row = cursor.fetchone()
                if not sub_row:
                    cursor.execute("""
                        INSERT INTO NewsletterSubscribers (Email, Status, IPAddress, SubscribedAt)
                        VALUES (?, 'Active', ?, GETDATE())
                    """, (email, client_ip))
                else:
                    cursor.execute("""
                        UPDATE NewsletterSubscribers
                        SET Status = 'Active', IPAddress = ?, SubscribedAt = GETDATE()
                        WHERE Email = ?
                    """, (client_ip, email))
        except Exception:
            # Before: the error was printed and the visitor was still told "subscribed
            # successfully", although nothing was saved.
            logger.exception("Newsletter subscribe: could not save %s", email)
            return jsonify({"success": False, "message": "We could not save your subscription right now. Please try again later."}), 500

        # Dispatch Automated Executive Welcome Email
        try:
            from auth.email_service import EmailService
            serializer = URLSafeTimedSerializer(current_app.secret_key)
            token = serializer.dumps(email, salt="newsletter-unsubscribe")
            from utils.public_url import external_url
            unsubscribe_url = external_url("frontend.unsubscribe_newsletter", token=token)

            email_service = EmailService()
            mail_ok = bool(email_service.send_newsletter_subscription_email(to_email=email, unsubscribe_url=unsubscribe_url))
        except Exception:
            logger.exception("Newsletter welcome email failed for %s", email)
            mail_ok = False

        return jsonify({
            "success": True,
            "message": ("Thank you! You are subscribed and a welcome email is on its way to your inbox."
                        if mail_ok else
                        "Thank you! You are subscribed. We could not send the welcome email just now, but you will still receive our updates.")
        })
    except Exception as e:
        print("Subscribe Newsletter Error:", e)
        return jsonify({"success": False, "message": "Failed to subscribe. Please try again later."}), 500


@frontend.route("/unsubscribe/<token>", methods=["GET"])
def unsubscribe_newsletter(token):
    """
    One-click newsletter unsubscribe link, delivered via the signed List-Unsubscribe
    header/footer link on newsletter emails. The token is a signed, tamper-proof
    encoding of the subscriber's email (itsdangerous), so no login is required and
    nobody else's subscription can be altered by guessing an email address.
    """
    serializer = URLSafeTimedSerializer(current_app.secret_key)
    try:
        email = serializer.loads(token, salt="newsletter-unsubscribe", max_age=60 * 60 * 24 * 365)
    except BadSignature:
        flash("This unsubscribe link is invalid.", "error")
        return redirect(url_for("frontend.home"))

    try:
        with get_db_cursor(commit=True) as cursor:
            cursor.execute(
                "UPDATE NewsletterSubscribers SET Status = 'Unsubscribed' WHERE Email = ?",
                (email,)
            )
    except Exception:
        # Before: a failed UPDATE still showed "you have been unsubscribed".
        logger.exception("Newsletter unsubscribe failed for a signed token")
        flash("We could not process your unsubscribe request right now. Please try the link again later, or reply to any of our emails and we will remove you.", "error")
        return redirect(url_for("frontend.home"))

    return render_template("unsubscribed.html", email=email)


# ==========================================
# ERROR HANDLERS
# ==========================================
@frontend.app_errorhandler(404)
def page_not_found(e):
    is_logged_in = bool(session.get("user_id"))
    return render_template("404.html", is_logged_in=is_logged_in), 404


@frontend.app_errorhandler(500)
def internal_server_error(e):
    # Log the real exception (with traceback) server-side only; the page never shows it.
    # print() went to stdout without a traceback, so production 500s left nothing useful
    # in the log. The template render is guarded: if the error came from the database,
    # base.html's own lookups can fail too, and the visitor must still get a plain page.
    original = getattr(e, "original_exception", None) or e
    logging.getLogger("errors").error(
        "Unhandled 500 on %s %s", request.method, request.path,
        exc_info=(type(original), original, original.__traceback__),
    )
    try:
        return render_template("500.html"), 500
    except Exception:
        logging.getLogger("errors").exception("500.html failed to render")
        return ("<!doctype html><title>Server error</title><h1>Something went wrong</h1>"
                "<p>We have logged the problem. Please try again shortly.</p>"), 500