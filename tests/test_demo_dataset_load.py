"""
End-to-end tests for the 1-Click Demo Data feature on the Dashboard:
- Empty-state and quick-action buttons render on /dashboard.
- POST /dashboard/load-demo-dataset requires login and Analyst/Manager/Admin role.
- Loading 'retail' (100 rows) and 'pharmacy' (20 rows) ingests into the user's
  encrypted vault, records metadata in Datasets, invalidates dashboard cache,
  and redirects directly to /chat?dataset_id=<id>.
- Loading the same demo dataset twice auto-versions cleanly without errors.
"""
from cryptography.fernet import Fernet
import pytest

from database import connection as db
from utils import dataset_vault as vault


@pytest.fixture
def demo_client(tmp_path, monkeypatch):
    db_file = str(tmp_path / "demo_load.db")
    monkeypatch.setenv("SECRET_KEY", "test-demo-secret-key-64-bytes-long-for-testing-only-123456")
    monkeypatch.setenv("ALLOW_SQLITE_FALLBACK", "true")
    monkeypatch.setenv("DATASET_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("RATE_LIMITS_ENABLED", "false")

    monkeypatch.setattr(db, "get_connection", lambda: db.SQLiteConnectionAdapter(db_file))
    import uploads.data_loader as dl
    monkeypatch.setattr(dl, "get_connection", lambda: db.SQLiteConnectionAdapter(db_file))
    monkeypatch.setattr(vault, "_schema_ready", False)
    monkeypatch.setattr(vault, "_meta_cache", {})
    vault._mirrors.clear()

    conn = db.SQLiteConnectionAdapter(db_file)
    db.init_sqlite_db(conn.conn)
    cur = conn.conn.cursor()
    cur.execute(
        "INSERT INTO Users (UserID, Username, FullName, Email, PasswordHash, IsActive, IsVerified, Role, SubscriptionStatus) "
        "VALUES (11, 'analyst1', 'Test Analyst', 'analyst1@example.com', 'x', 1, 1, 'Analyst', 'free')"
    )
    cur.execute(
        "INSERT INTO Users (UserID, Username, FullName, Email, PasswordHash, IsActive, IsVerified, Role, SubscriptionStatus) "
        "VALUES (12, 'suspended1', 'Suspended User', 'suspended1@example.com', 'x', 0, 1, 'Analyst', 'suspended')"
    )
    conn.conn.commit()
    conn.close()

    import importlib
    import sys
    import utils.scheduler as sched
    monkeypatch.setattr(sched, "start_scheduler", lambda: None)
    monkeypatch.setattr(db, "_db_initialized", True, raising=False)
    sys.modules.pop("run", None)
    run = importlib.import_module("run")
    app = run.app
    app.config["WTF_CSRF_ENABLED"] = False

    yield app.test_client()

    sys.modules.pop("run", None)


def test_demo_dataset_requires_auth_and_active_user(demo_client):
    # Unauthenticated visitor redirected to login
    res = demo_client.post("/dashboard/load-demo-dataset", data={"dataset_choice": "retail"})
    assert res.status_code == 302
    assert "/auth/login" in res.headers.get("Location", "")

    # Suspended user is blocked and redirected to login
    with demo_client.session_transaction() as sess:
        sess["user_id"] = 12
        sess["user_role"] = "Analyst"
        sess["user_name"] = "suspended1"
    res = demo_client.post("/dashboard/load-demo-dataset", data={"dataset_choice": "retail"})
    assert res.status_code == 302
    assert "/auth/login" in res.headers.get("Location", "")


def test_one_click_demo_dataset_end_to_end(demo_client):
    with demo_client.session_transaction() as sess:
        sess["user_id"] = 11
        sess["user_role"] = "Analyst"
        sess["user_name"] = "analyst1"

    # 1. Empty dashboard renders 1-click demo buttons
    dash = demo_client.get("/dashboard")
    assert dash.status_code == 200
    dash_html = dash.data.decode("utf-8")
    assert "/dashboard/load-demo-dataset" in dash_html
    assert "Load Retail Sales (100 Orders)" in dash_html
    assert "Load Pharmacy Stock (20 Items)" in dash_html

    # 2. Load Retail demo dataset
    res_retail = demo_client.post(
        "/dashboard/load-demo-dataset",
        data={"dataset_choice": "retail"},
        follow_redirects=False,
    )
    assert res_retail.status_code == 302
    loc = res_retail.headers.get("Location", "")
    assert "/chat?dataset_id=" in loc

    # 3. Follow redirect to /chat
    chat_res = demo_client.get(loc)
    assert chat_res.status_code == 200
    assert "Sample_Retail_Sales.csv" in chat_res.data.decode("utf-8")

    # 4. Dashboard now shows the dataset (cache invalidated)
    dash_after = demo_client.get("/dashboard")
    assert dash_after.status_code == 200
    dash_after_html = dash_after.data.decode("utf-8")
    assert "Sample_Retail_Sales.csv" in dash_after_html
    assert "Try Demo Data" in dash_after_html

    # 5. Load Pharmacy demo dataset
    res_pharm = demo_client.post(
        "/dashboard/load-demo-dataset",
        data={"dataset_choice": "pharmacy"},
        follow_redirects=False,
    )
    assert res_pharm.status_code == 302
    assert "/chat?dataset_id=" in res_pharm.headers.get("Location", "")

    # 6. Load Retail a second time -> auto-versions cleanly
    res_retail2 = demo_client.post(
        "/dashboard/load-demo-dataset",
        data={"dataset_choice": "retail"},
        follow_redirects=False,
    )
    assert res_retail2.status_code == 302
    assert "/chat?dataset_id=" in res_retail2.headers.get("Location", "")

    # Verify DB metadata counts
    with db.get_db_cursor() as cursor:
        cursor.execute(
            "SELECT OriginalFileName, TotalRows FROM Datasets WHERE UserID = 11 ORDER BY DatasetID ASC"
        )
        rows = cursor.fetchall()
    assert rows == [
        ("Sample_Retail_Sales.csv", 100),
        ("Sample_Pharmacy_Inventory.csv", 20),
        ("Sample_Retail_Sales (2).csv", 100),
    ]
