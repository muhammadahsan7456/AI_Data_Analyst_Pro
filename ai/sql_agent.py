def _dialect_rules(dialect: str, table_name: str) -> dict:
    """
    Syntax the model must use. Uploaded datasets are stored in the encrypted vault and every
    query on them actually runs on an in-memory SQLite copy (utils/dataset_vault.py), after a
    regex T-SQL -> SQLite translation that only covers a handful of functions. Asking the
    model for T-SQL there produced FORMAT/DATENAME/DATEDIFF/CONVERT/STRING_AGG queries that
    failed (or, worse, ran with a different meaning) on SQLite. So the prompt now asks for the
    dialect the query will really run on.
    """
    if dialect == "sqlite":
        return {
            "name": "SQLite",
            "first": f'SELECT * FROM [{table_name}] ORDER BY [RecordID] ASC LIMIT 10;',
            "last": f'SELECT * FROM [{table_name}] ORDER BY [RecordID] DESC LIMIT 20;',
            "top": f'SELECT [Product], SUM([Amount]) AS [Total_Amount] FROM [{table_name}] GROUP BY [Product] ORDER BY [Total_Amount] DESC LIMIT 10;',
            "low": f'SELECT * FROM [{table_name}] ORDER BY [Amount] ASC LIMIT 10;',
            "dest": f'SELECT [Destination], COUNT(*) AS [Order_Count] FROM [{table_name}] GROUP BY [Destination] ORDER BY [Order_Count] DESC LIMIT 10;',
            "syntax": (
                "- Write SQLite SQL. Use LIMIT N (never TOP). Quote column names with square brackets [Column].\n"
                "- Dates are stored as TEXT. Month: strftime('%Y-%m', [DateCol]); year: strftime('%Y', [DateCol]); "
                "compare dates with date([DateCol]) >= '2025-01-01'. Use date('now') for today.\n"
                "- Do NOT use T-SQL functions: no TOP, FORMAT, DATEPART, DATENAME, DATEDIFF, YEAR(), MONTH(), "
                "GETDATE, ISNULL, TRY_CAST, CONVERT, LEN, STRING_AGG, PERCENTILE_CONT.\n"
                "- Numbers stored as text must be cast: CAST(REPLACE([Col], ',', '') AS REAL).\n"
                "- Median: there is no MEDIAN(); use ORDER BY with LIMIT 1 OFFSET (COUNT(*)-1)/2 in a subquery, "
                "or a window function (ROW_NUMBER/COUNT OVER()).\n"
                "- String concatenation uses ||. Use ROUND(x, 2) for money and percentages."
            ),
        }
    return {
        "name": "Microsoft SQL Server T-SQL",
        "first": f"SELECT TOP 10 * FROM [{table_name}] ORDER BY [RecordID] ASC;",
        "last": f"SELECT TOP 20 * FROM [{table_name}] ORDER BY [RecordID] DESC;",
        "top": f"SELECT TOP 10 [Product], SUM([Amount]) AS [Total_Amount] FROM [{table_name}] GROUP BY [Product] ORDER BY [Total_Amount] DESC;",
        "low": f"SELECT TOP 10 * FROM [{table_name}] ORDER BY [Amount] ASC;",
        "dest": f"SELECT TOP 10 [Destination], COUNT(*) AS [Order_Count] FROM [{table_name}] GROUP BY [Destination] ORDER BY [Order_Count] DESC;",
        "syntax": (
            "- Write Microsoft SQL Server T-SQL. Use TOP N instead of LIMIT. Enclose column names in square brackets [ColumnName].\n"
            "- Numbers stored as text must be cast: TRY_CAST(REPLACE([Col], ',', '') AS FLOAT).\n"
            "- Use ROUND(x, 2) for money and percentages."
        ),
    }


def generate_sql_prompt(question: str, table_name: str, columns: str, sample_data_text: str = "",
                        dialect: str = "tsql", schema_text: str = "", previous_question: str = "") -> str:
    """
    Build the SQL-generation prompt: the dataset's columns with their types and real values,
    sample rows, the dialect the query will actually run on, and the answer-shape rules.
    """
    d = _dialect_rules(dialect, table_name)
    sample_context = ""
    if sample_data_text:
        sample_context = f"\nSAMPLE DATA RECORDS (to show column value formats):\n{sample_data_text}\n"
    schema_context = f"\nCOLUMN TYPES AND VALUES:\n{schema_text}\n" if schema_text else ""
    prev_context = (f"\nPREVIOUS QUESTION IN THIS CONVERSATION (use it only if the new question is a follow-up):\n"
                    f"{previous_question}\n") if previous_question else ""

    return f"""You are a senior data analyst who writes one {d['name']} SELECT query that answers the user's question about ONE uploaded table.

STRICT DOMAIN GUARDRAIL:
- If the question is general knowledge, programming, or otherwise not answerable from the table [{table_name}], respond with EXACTLY:
  I can only answer questions related to the uploaded dataset.

DATABASE CONTEXT:
- Table Name: [{table_name}]
- Columns:
{columns}
{schema_context}{sample_context}{prev_context}
ANSWER-SHAPE RULES (most important):
A. Return the ANSWER, not raw rows. "which X has the highest Y" -> GROUP BY X, aggregate Y, ORDER BY it DESC, keep 1 (or N if asked). "total/average Y" -> one aggregated number. "Y by X" -> GROUP BY X. Only use SELECT * when the user asks to see records.
B. Always include the grouping column(s) next to the aggregate, and give every computed column a clear alias in square brackets (e.g. [Total_Revenue]).
C. Pick the column whose meaning matches the question (e.g. revenue -> a revenue/sales/total amount column, NOT a unit price; profit -> a profit column). Never substitute an unrelated column. If the question is about the data but no column can answer it, respond with exactly one line: NO_MATCHING_COLUMN: <what is missing, in a few words>
D. Filter values must match the real values listed above (exact spelling/case); use LIKE '%value%' only when unsure.
E. Apply EVERY condition in the question (dates, months, thresholds, categories). Do not drop any.
F. Percentages and shares: compute part * 100.0 / total explicitly.

SORTING & ROW LIMIT RULES:
1. "first N" / "shuru ke" / "pehle N" -> order by RecordID ascending. Example: {d['first']}
2. "last N" / "aakhri" / "recent" -> order by RecordID (or the date) descending. Example: {d['last']}
3. "top N" / "highest" / "best" / "most" -> order by the metric descending. Example: {d['top']}
4. "lowest N" / "bottom" / "sab se kam" -> order by the metric ascending. Example: {d['low']}
5. "sara data" / "pura data" / "all records" / "show all" -> no row limit.

ROMAN URDU GLOSSARY:
- "batao", "dikhao", "nikalo", "pesh karo" = show; "kitne", "kitni", "kitna", "tadaad" = count/how many
- "sab se zyada" = highest; "sab se kam" = lowest; "munafa" = profit; "kamai" / "farokht" = sales/revenue
- "mahine ke hisab se" = by month; "shehar" = city. Example: {d['dest']}

PAKISTAN CITY CODES (only if the data uses 3-letter codes): Karachi KHI, Lahore LHR/LHE, Islamabad ISB, Rawalpindi RWP, Multan MUX, Peshawar PEW, Faisalabad FSD, Sialkot SKT, Quetta UET, Hyderabad HDD. Match both code and name.

SYNTAX RULES:
{d['syntax']}
- Return ONLY the raw SQL query, starting with SELECT (or WITH) and ending with a semicolon. No markdown, no explanation, no comments.
- Read-only: absolutely NO INSERT, UPDATE, DELETE, DROP, ALTER, EXEC, or CREATE.

USER QUESTION:
{question}

RESPONSE:"""


def explain_result(question: str, result_summary: str) -> str:
    """
    Generate prompt for explaining query results in business terms.
    """
    return f"""You are a Senior Business Data Analyst explaining dataset insights to business executives.

USER QUESTION:
{question}

QUERY RESULT DATA:
{result_summary}

INSTRUCTIONS:
- Explain what the data means clearly and concisely.
- Use 3 to 5 bullet points.
- Highlight key insights, numbers, maximums, or business trends visible in the data.
- Do NOT talk about SQL syntax, database queries, or tech stack.
- Keep tone professional, analytical, and executive-ready."""
