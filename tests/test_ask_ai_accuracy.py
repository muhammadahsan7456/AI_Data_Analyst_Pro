"""
Ask AI accuracy regressions (branch fix/ask-ai-accuracy).

Runs the real Ask AI pipeline (execute_multi_concept_analysis -> execute_sql_with_retry ->
query plan / fast patterns -> run_query) on the app's own 1-click retail demo dataset,
stored exactly the way production stores an upload (encrypted vault, queried through the
in-memory SQLite mirror), and checks every answer against pandas on the same rows.

No LLM key is used. Where a question needs the LLM, the LLM call is replaced by a stub
that records the prompt, so the tests check what the model would be told and that the
SQL it returns is executed - never a real API call.
"""
import pandas as pd
import pytest
from cryptography.fernet import Fernet

from ai import gemini
from ai.metric_resolver import resolve_metric_column, resolve_groupby_column
from database import connection as db
from utils import dataset_vault as vault

TABLE = "acc_retail_u1"


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    db_file = str(tmp_path_factory.mktemp("acc") / "acc.db")
    mp.setenv("DATASET_ENCRYPTION_KEY", Fernet.generate_key().decode())
    mp.setattr(db, "get_connection", lambda: db.SQLiteConnectionAdapter(db_file))
    import uploads.data_loader as dl
    mp.setattr(dl, "get_connection", lambda: db.SQLiteConnectionAdapter(db_file))
    mp.setattr(vault, "_schema_ready", False)
    mp.setattr(vault, "_meta_cache", {})
    mp.delenv("OPENROUTER_API_KEY", raising=False)
    mp.setattr(gemini, "client", None)
    mp.setattr(gemini, "api_key", "")
    vault._mirrors.clear()
    from utils.cache import system_cache
    if system_cache:
        system_cache.clear()

    from utils.demo_datasets import get_demo_csv
    from uploads.multi_loader import parse_uploaded_file
    from uploads.data_loader import create_table, insert_dataframe
    fn, bio = get_demo_csv("retail")
    bio.filename = fn
    df = parse_uploaded_file(bio, "csv", "CSV")
    create_table(TABLE, df.copy())
    insert_dataframe(TABLE, df)
    cols = db.get_table_columns(TABLE)
    yield df, cols
    mp.undo()


def ask(q, cols):
    from ai.multi_concept_engine import execute_multi_concept_analysis
    return execute_multi_concept_analysis(q, TABLE, cols)


def scalar(res):
    assert res["success"], res.get("error")
    d = res["df"]
    assert d.shape == (1, 1), (res.get("sql"), d)
    return float(d.iloc[0, 0])


def grouped(res, label_col):
    """{label: value} from a (metric, label) result, whatever the column order."""
    assert res["success"], res.get("error")
    d = res["df"]
    assert label_col in d.columns, (res.get("sql"), list(d.columns))
    val_col = [c for c in d.columns if c != label_col and pd.api.types.is_numeric_dtype(d[c])][-1]
    return dict(zip(d[label_col], d[val_col].astype(float)))


# ----------------------------------------------------------------- metric / group resolution

def test_total_revenue_uses_the_revenue_column_not_unit_price(data):
    df, cols = data
    assert scalar(ask("what is the total revenue", cols)) == pytest.approx(df["Total_Revenue_PKR"].sum())


def test_total_profit_with_filter_uses_profit_column(data):
    df, cols = data
    want = df.loc[df.Customer_City == "Karachi", "Gross_Profit_PKR"].sum()
    assert scalar(ask("total profit in Karachi", cols)) == pytest.approx(want)


def test_average_order_value_is_average_revenue(data):
    df, cols = data
    assert scalar(ask("average order value", cols)) == pytest.approx(round(df["Total_Revenue_PKR"].mean(), 2))


def test_which_city_has_highest_revenue_groups_by_city(data):
    df, cols = data
    got = grouped(ask("which city has the highest revenue", cols), "Customer_City")
    want = df.groupby("Customer_City")["Total_Revenue_PKR"].sum()
    assert max(got, key=got.get) == want.idxmax()
    assert got[want.idxmax()] == pytest.approx(want.max())


def test_top_products_by_profit_ranks_products_not_rows(data):
    df, cols = data
    res = ask("top 5 products by profit", cols)
    got = grouped(res, "Product_Name")
    want = df.groupby("Product_Name")["Gross_Profit_PKR"].sum().sort_values(ascending=False).head(5)
    assert len(got) == 5
    assert set(got) == set(want.index)


def test_top_3_cities_plural_resolves_to_city_column(data):
    df, cols = data
    got = grouped(ask("top 3 cities by revenue", cols), "Customer_City")
    want = df.groupby("Customer_City")["Total_Revenue_PKR"].sum().sort_values(ascending=False).head(3)
    assert set(got) == set(want.index)


def test_best_selling_product_is_by_units(data):
    df, cols = data
    got = grouped(ask("best selling product", cols), "Product_Name")
    want = df.groupby("Product_Name")["Quantity"].sum()
    assert max(got, key=got.get) in set(want[want == want.max()].index)


def test_average_per_order_is_not_grouped_by_order_date(data):
    df, cols = data
    assert scalar(ask("what is the average quantity per order", cols)) == pytest.approx(round(df["Quantity"].mean(), 2))


def test_unique_products_counts_distinct_names(data):
    df, cols = data
    assert scalar(ask("how many unique products", cols)) == df["Product_Name"].nunique()


def test_resolver_units():
    nums = ["Quantity", "Unit_Price_PKR", "Total_Revenue_PKR", "COGS_PKR", "Gross_Profit_PKR"]
    assert resolve_metric_column("total revenue", nums)[0] == "Total_Revenue_PKR"
    assert resolve_metric_column("total profit", nums)[0] == "Gross_Profit_PKR"
    assert resolve_metric_column("total cost", nums)[0] == "COGS_PKR"
    assert resolve_metric_column("unit price", nums)[0] == "Unit_Price_PKR"
    cats = ["Customer_City", "Customer_Gender", "Product_Category", "Product_Name", "Payment_Method"]
    assert resolve_groupby_column("which city has the highest revenue", cats) == "Customer_City"
    assert resolve_groupby_column("top 5 products by profit", cats) == "Product_Name"
    assert resolve_groupby_column("revenue by product category", cats) == "Product_Category"
    assert resolve_groupby_column("how many female customers", cats) is None


# ----------------------------------------------------------------- constraints are not dropped

def test_bare_month_filter_is_applied(data):
    df, cols = data
    want = (pd.to_datetime(df.Order_Date).dt.month == 10).sum()
    assert scalar(ask("how many orders in October", cols)) == want


def test_month_year_filter_runs_on_vault_sqlite(data):
    df, cols = data
    d = pd.to_datetime(df.Order_Date)
    want = ((d.dt.month == 10) & (d.dt.year == 2026)).sum()
    assert scalar(ask("how many orders in October 2026", cols)) == want


def test_number_before_column_threshold_is_applied(data):
    df, cols = data
    res = ask("show me orders above 10000 revenue", cols)
    assert res["success"]
    assert len(res["df"]) == (df.Total_Revenue_PKR > 10000).sum()


# ----------------------------------------------------------------- refusals that were wrong

@pytest.mark.parametrize("q", ["show revenue by city", "monthly revenue", "compare Karachi and Lahore revenue"])
def test_valid_questions_are_not_refused_as_missing_columns(data, q):
    _, cols = data
    res = ask(q, cols)
    assert res["success"], res.get("error")


def test_missing_measure_is_reported(data):
    _, cols = data
    res = ask("list discount", cols)
    assert not res["success"] and res.get("is_data_not_found")
    assert "discount" in res["error"]


# ----------------------------------------------------------------- dates on the vault SQLite copy

def test_revenue_by_year_groups_by_year_not_day(data):
    df, cols = data
    got = grouped(ask("Total_Revenue_PKR by year", cols), "Year")
    assert got == {"2026": pytest.approx(df.Total_Revenue_PKR.sum())}


def test_revenue_by_quarter_runs(data):
    df, cols = data
    res = ask("Total_Revenue_PKR by quarter", cols)
    assert res["success"], res.get("error")
    assert res["df"].iloc[:, 0].sum() == pytest.approx(df.Total_Revenue_PKR.sum())


def test_sqlite_translation_handles_nested_date_functions():
    t = db.adapt_tsql_for_sqlite
    assert "YEAR(" not in t("SELECT 1 FROM t WHERE YEAR(TRY_CAST([D] AS DATE)) = ?")
    assert "strftime('%Y', date([D]))" in t("SELECT FORMAT(TRY_CAST([D] AS DATE), 'yyyy') FROM t")
    assert "DATEPART" not in t("SELECT DATEPART(q, TRY_CAST([D] AS DATE)) FROM t")


# ----------------------------------------------------------------- typo corrector

@pytest.mark.parametrize("q", ["show last 5 records", "what are total sales this year", "list items sold last week"])
def test_real_words_are_not_corrected(data, q):
    _, cols = data
    corrected, notes = gemini.correct_question_with_notes(q, cols, TABLE)
    assert corrected.lower() == q.lower(), (corrected, notes)


def test_last_n_records_returns_last_rows(data):
    df, cols = data
    res = ask("show last 5 records", cols)
    assert res["success"] and len(res["df"]) == 5
    assert list(res["df"]["Order_ID"]) == list(df["Order_ID"].iloc[::-1].head(5))


# ----------------------------------------------------------------- no silent raw-row answers

@pytest.mark.parametrize("q", ["what is the median order value", "what share of revenue comes from Karachi",
                               "what is the profit margin by category"])
def test_unsupported_analysis_is_not_answered_with_raw_rows(data, q):
    _, cols = data
    res = ask(q, cols)
    # no LLM in this test: an honest "couldn't match" instead of SELECT * presented as the answer
    assert not res["success"]
    assert res.get("is_data_not_found")


def test_unsupported_analysis_goes_to_llm_with_sqlite_dialect_and_schema(data, monkeypatch):
    df, cols = data
    seen = {}

    def fake_ask(prompt, **kw):
        seen["prompt"], seen["kw"] = prompt, kw
        return ("SELECT AVG(v) AS [Median_Order_Value] FROM (SELECT [Total_Revenue_PKR] AS v FROM [acc_retail_u1] "
                "ORDER BY v LIMIT 2 - (SELECT COUNT(*) FROM [acc_retail_u1]) % 2 "
                "OFFSET (SELECT (COUNT(*) - 1) / 2 FROM [acc_retail_u1]));"), "stub-model"

    monkeypatch.setattr(gemini, "ask_gemini", fake_ask)
    from utils.cache import system_cache
    system_cache.clear()
    res = ask("what is the median order value", cols)
    assert res["success"], res.get("error")
    assert float(res["df"].iloc[0, 0]) == pytest.approx(df.Total_Revenue_PKR.median())
    p = seen["prompt"]
    assert "SQLite" in p and "LIMIT" in p and "never TOP" in p
    assert "Total_Revenue_PKR]: number" in p          # column types are given
    assert "Karachi" in p and "Lahore" in p            # real category values are given
    assert seen["kw"].get("temperature") == 0.0
    assert res["model_used"] == "stub-model"


def test_clean_sql_response_keeps_cte_and_sqlite_limit():
    sql = "```sql\nWITH t AS (SELECT a FROM x) SELECT * FROM t LIMIT 5;\n```"
    assert gemini.clean_sql_response(sql, dialect="sqlite") == "WITH t AS (SELECT a FROM x) SELECT * FROM t LIMIT 5;"
    assert gemini.clean_sql_response("SELECT a FROM x WHERE b = 'p;q' LIMIT 3;", dialect="tsql") == "SELECT TOP 3 a FROM x WHERE b = 'p;q';"
    assert gemini.clean_sql_response("NO_MATCHING_COLUMN: no discount column").startswith(gemini.NO_MATCHING_COLUMN_TAG)
    assert gemini.clean_sql_response("SELECT 1; DROP TABLE x;") == "SELECT 1;"
    assert gemini.clean_sql_response("DELETE FROM x;") == gemini.UNRELATED_MESSAGE


# ----------------------------------------------------------------- explanations

def test_fallback_explanation_states_the_top_group(data):
    _, cols = data
    res = ask("which city has the highest revenue", cols)
    text, model = gemini.generate_data_business_summary("demo", res["df"], "which city has the highest revenue")
    top = res["df"].sort_values(res["df"].columns[0], ascending=False).iloc[0]["Customer_City"]
    assert model is None
    assert f"**{top}** has the highest" in text
    assert "Prioritize highest-performing segments" not in text


def test_grounding_check_rejects_invented_numbers():
    df = pd.DataFrame({"City": ["Karachi", "Lahore"], "Revenue": [110700.0, 47900.0]})
    good = "### Direct Answer\n**Karachi** leads with **110,700** (69.8% of the two cities).\n### More"
    bad = "### Direct Answer\n**Karachi** leads with **245,300** in revenue, about 3.2M overall.\n### More"
    assert gemini.answer_is_grounded(good, df)
    assert not gemini.answer_is_grounded(bad, df)


def test_duplicate_audit_counts_extra_rows():
    df = pd.DataFrame({"Phone": ["0300", "0311"], "Duplicate_Count": [3, 2]})
    text, _ = gemini.generate_data_business_summary("t", df, "duplicate phone numbers")
    assert "**2** distinct value" in text and "**3** extra" in text
