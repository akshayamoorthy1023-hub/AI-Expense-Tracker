import hashlib
import os
import re
import sqlite3
from datetime import date
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st
from google import genai


# ---------------------------- APP SETTINGS ----------------------------
APP_TITLE = "ExpenseWise AI"
DB_PATH = Path("expense_tracker.db")
CATEGORIES = [
    "Food", "Travel", "Shopping", "Bills", "Entertainment",
    "Health", "Education", "Groceries", "Transfer", "Other"
]

st.set_page_config(page_title=APP_TITLE, page_icon="💸", layout="wide")


# ---------------------------- DATABASE ----------------------------
def get_connection():
    return sqlite3.connect(DB_PATH)


def init_db():
    with get_connection() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                txn_date TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                payment_app TEXT NOT NULL,
                txn_hash TEXT NOT NULL UNIQUE
            )
            """
        )


def create_txn_hash(txn_date, description, amount, payment_app, external_id=""):
    # Prefer the payment provider's transaction ID when the CSV contains one.
    if external_id:
        raw = f"{payment_app}|{external_id}"
    else:
        raw = f"{txn_date}|{description.strip().lower()}|{amount:.2f}|{payment_app.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def add_expense(txn_date, description, amount, category, payment_app, external_id=""):
    txn_hash = create_txn_hash(txn_date, description, amount, payment_app, external_id)
    with get_connection() as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO expenses
            (txn_date, description, amount, category, payment_app, txn_hash)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (txn_date, description, float(amount), category, payment_app, txn_hash),
        )
        return cursor.rowcount == 1


def get_expenses():
    with get_connection() as conn:
        df = pd.read_sql_query(
            "SELECT id, txn_date, description, amount, category, payment_app FROM expenses ORDER BY txn_date DESC, id DESC",
            conn,
        )
    if not df.empty:
        df["txn_date"] = pd.to_datetime(df["txn_date"], errors="coerce")
    return df


# ---------------------------- CATEGORISATION ----------------------------
def guess_category(description):
    text = str(description).lower()
    rules = {
        "Food": ["restaurant", "cafe", "coffee", "swiggy", "zomato", "food", "hotel", "bakery"],
        "Travel": ["uber", "ola", "rapido", "taxi", "fuel", "petrol", "bus", "train", "flight", "metro"],
        "Shopping": ["amazon", "flipkart", "myntra", "shopping", "mall", "store"],
        "Bills": ["electricity", "water bill", "recharge", "mobile bill", "broadband", "insurance", "gas"],
        "Entertainment": ["movie", "cinema", "netflix", "spotify", "prime video", "game"],
        "Health": ["hospital", "pharmacy", "medical", "clinic", "doctor", "medicine"],
        "Education": ["college", "school", "course", "books", "tuition", "udemy"],
        "Groceries": ["grocery", "supermarket", "vegetables", "provision", "mart"],
    }
    for category, keywords in rules.items():
        if any(keyword in text for keyword in keywords):
            return category
    return "Other"


# ---------------------------- CSV IMPORT ----------------------------
def normalise_csv_columns(df):
    aliases = {
        "date": "date",
        "transaction date": "date",
        "txn date": "date",
        "description": "description",
        "details": "description",
        "remarks": "description",
        "narration": "description",
        "merchant": "description",
        "amount": "amount",
        "transaction amount": "amount",
        "type": "type",
        "transaction type": "type",
        "debit/credit": "type",
        "dr/cr": "type",
        "payment app": "payment_app",
        "app": "payment_app",
        "source": "payment_app",
        "transaction id": "transaction_id",
        "txn id": "transaction_id",
        "reference": "transaction_id",
        "utr": "transaction_id",
    }
    renamed = {}
    for column in df.columns:
        cleaned = str(column).replace("\ufeff", "").strip().lower()
        renamed[column] = aliases.get(cleaned, cleaned.replace(" ", "_"))
    return df.rename(columns=renamed)


def parse_amount(value):
    if pd.isna(value):
        return None
    cleaned = re.sub(r"[^0-9.\-]", "", str(value).replace(",", ""))
    try:
        return float(cleaned)
    except ValueError:
        return None


def import_transactions(uploaded_file):
    uploaded_file.seek(0)
    raw_df = pd.read_csv(uploaded_file, encoding="utf-8-sig")
    df = normalise_csv_columns(raw_df)

    required = {"date", "description", "amount", "type"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            "Missing required CSV column(s): " + ", ".join(sorted(missing))
            + ". Required columns are Date, Description, Amount and Type."
        )

    imported = 0
    skipped = 0
    for _, row in df.iterrows():
        parsed_date = pd.to_datetime(row.get("date"), dayfirst=True, errors="coerce")
        amount = parse_amount(row.get("amount"))
        description = str(row.get("description", "")).strip()
        tx_type = str(row.get("type", "")).strip().lower()
        payment_app = str(row.get("payment_app", "Imported e-payment")).strip()
        external_id = str(row.get("transaction_id", "")).strip()

        if pd.isna(parsed_date) or amount is None or not description or description.lower() == "nan":
            skipped += 1
            continue

        # Import only outgoing payments. Credits, refunds and received transfers are excluded.
        if tx_type in {"credit", "cr", "received", "refund", "cashback", "income"}:
            skipped += 1
            continue
        if tx_type not in {"debit", "dr", "paid", "sent", "purchase", "withdrawal", "expense"}:
            # A negative amount can identify a debit if the export has no standard debit label.
            if amount >= 0:
                skipped += 1
                continue

        amount = abs(amount)
        txn_date = parsed_date.strftime("%Y-%m-%d")
        category = guess_category(description)
        if add_expense(txn_date, description, amount, category, payment_app or "Imported e-payment", external_id):
            imported += 1
        else:
            skipped += 1

    return imported, skipped


def get_secret(name, default=None):
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


# ---------------------------- APP ----------------------------
init_db()
st.title("💸 ExpenseWise AI")
st.caption("Track your spending, import e-payment transactions, and get AI-powered budget insights.")

# Add a transaction manually or import an e-payment CSV from the sidebar.
with st.sidebar:
    st.header("Add an expense")
    with st.form("add_expense_form", clear_on_submit=True):
        entry_date = st.date_input("Date", value=date.today())
        description = st.text_input("Description", placeholder="Example: Lunch, bus ticket")
        amount = st.number_input("Amount (₹)", min_value=0.0, step=10.0, format="%.2f")
        category = st.selectbox("Category", CATEGORIES)
        payment_app = st.selectbox(
            "Paid using",
            ["Google Pay", "PhonePe", "Paytm", "BHIM", "Bank / Other", "Cash"],
        )
        submitted = st.form_submit_button("Save expense", use_container_width=True)
        if submitted:
            if not description.strip() or amount <= 0:
                st.error("Enter a description and an amount greater than zero.")
            else:
                saved = add_expense(
                    entry_date.strftime("%Y-%m-%d"),
                    description.strip(),
                    amount,
                    category,
                    payment_app,
                )
                if saved:
                    st.success("Expense saved.")
                    st.rerun()
                else:
                    st.info("This transaction already exists.")

    st.divider()
    st.header("Import e-payment history")
    uploaded_file = st.file_uploader("Upload a CSV file", type=["csv"])
    st.caption("Use a CSV exported from your payment app or bank. See the sample file included with this project.")
    if st.button("Import CSV", disabled=uploaded_file is None, use_container_width=True):
        try:
            imported_count, skipped_count = import_transactions(uploaded_file)
            st.success(f"Added {imported_count} expense(s). Skipped {skipped_count} credit, invalid or duplicate row(s).")
            st.rerun()
        except Exception as exc:
            st.error(f"Could not import this file: {exc}")

# Load data after any sidebar action.
data = get_expenses()
if not data.empty:
    data["date_only"] = data["txn_date"].dt.date
    data["month"] = data["txn_date"].dt.to_period("M").astype(str)

# ---------------------------- DASHBOARD ----------------------------
tab_dashboard, tab_transactions, tab_ai = st.tabs(["📊 Dashboard", "🧾 Transactions", "✨ AI Insights"])

with tab_dashboard:
    st.subheader("Your spending overview")
    if data.empty:
        st.info("No expenses yet. Add one from the sidebar or import a payment-app CSV to get started.")
    else:
        today = pd.Timestamp.today().normalize()
        month_start = today.replace(day=1)
        this_month = data[(data["txn_date"] >= month_start) & (data["txn_date"] <= today)]
        today_total = data[data["txn_date"].dt.date == today.date()]["amount"].sum()
        month_total = this_month["amount"].sum()
        top_category = (
            this_month.groupby("category")["amount"].sum().idxmax()
            if not this_month.empty else "—"
        )

        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Spent this month", f"₹{month_total:,.2f}")
        k2.metric("Spent today", f"₹{today_total:,.2f}")
        k3.metric("Total transactions", f"{len(data):,}")
        k4.metric("Top category", top_category)

        left, right = st.columns(2)
        with left:
            category_totals = (
                this_month.groupby("category", as_index=False)["amount"].sum()
                .sort_values("amount", ascending=False)
            )
            st.markdown("**This month's spending by category**")
            if category_totals.empty:
                st.info("No spending recorded this month.")
            else:
                fig = px.pie(category_totals, names="category", values="amount", hole=0.45)
                st.plotly_chart(fig, use_container_width=True)
        with right:
            monthly_totals = (
                data.assign(month_start=data["txn_date"].dt.to_period("M").dt.to_timestamp())
                .groupby("month_start", as_index=False)["amount"].sum()
                .sort_values("month_start")
                .tail(6)
            )
            st.markdown("**Monthly spending trend (last 6 active months)**")
            fig = px.bar(monthly_totals, x="month_start", y="amount", labels={"month_start": "Month", "amount": "Amount (₹)"})
            st.plotly_chart(fig, use_container_width=True)

        st.markdown("**Recent expenses**")
        st.dataframe(
            data[["txn_date", "description", "category", "payment_app", "amount"]].head(8),
            use_container_width=True,
            hide_index=True,
            column_config={"amount": st.column_config.NumberColumn("Amount (₹)", format="₹%.2f")},
        )

with tab_transactions:
    st.subheader("Transaction history")
    if data.empty:
        st.info("Your imported and manually added expenses will appear here.")
    else:
        f1, f2 = st.columns(2)
        categories_selected = f1.multiselect("Filter by category", sorted(data["category"].unique()))
        apps_selected = f2.multiselect("Filter by payment app", sorted(data["payment_app"].unique()))
        filtered = data.copy()
        if categories_selected:
            filtered = filtered[filtered["category"].isin(categories_selected)]
        if apps_selected:
            filtered = filtered[filtered["payment_app"].isin(apps_selected)]

        st.dataframe(
            filtered[["txn_date", "description", "category", "payment_app", "amount"]],
            use_container_width=True,
            hide_index=True,
            column_config={
                "txn_date": st.column_config.DateColumn("Date"),
                "amount": st.column_config.NumberColumn("Amount (₹)", format="₹%.2f"),
            },
        )
        export_df = filtered[["txn_date", "description", "amount", "category", "payment_app"]].copy()
        export_df["txn_date"] = export_df["txn_date"].dt.strftime("%Y-%m-%d")
        st.download_button(
            "Download filtered transactions as CSV",
            data=export_df.to_csv(index=False).encode("utf-8"),
            file_name="my_expenses.csv",
            mime="text/csv",
        )

with tab_ai:
    st.subheader("AI spending assistant")
    st.write("Gemini reviews category totals only—not your individual transaction descriptions—to suggest practical ways to manage spending.")
    if data.empty:
        st.info("Add or import some expenses first to generate insights.")
    else:
        recent_start = pd.Timestamp.today().normalize() - pd.Timedelta(days=29)
        recent = data[data["txn_date"] >= recent_start]
        totals = recent.groupby("category")["amount"].sum().sort_values(ascending=False)
        st.markdown("**Last 30 days by category**")
        if totals.empty:
            st.info("No expenses found in the last 30 days.")
        else:
            st.dataframe(
                totals.rename("Amount (₹)").reset_index(),
                use_container_width=True,
                hide_index=True,
                column_config={"Amount (₹)": st.column_config.NumberColumn(format="₹%.2f")},
            )

        if st.button("Generate AI spending insights", type="primary", disabled=totals.empty):
            api_key = os.getenv("GEMINI_API_KEY") or get_secret("GEMINI_API_KEY")
            if not api_key:
                st.error("Gemini API key not found. Add GEMINI_API_KEY to .streamlit/secrets.toml, then restart the app.")
            else:
                model_name = os.getenv("GEMINI_MODEL") or get_secret("GEMINI_MODEL", "gemini-3.8-flash")
                summary = {str(category): round(float(value), 2) for category, value in totals.items()}
                prompt = (
                    "You are a practical personal budgeting assistant. Review these category totals "
                    "for the last 30 days, in Indian rupees. Give 3-5 concise observations and "
                    "realistic saving suggestions. Do not invent missing facts, shame the user, "
                    "or recommend investments. Mention that these are estimates based only on "
                    f"the provided data.\nCategory totals: {summary}"
                )
                try:
                    with st.spinner("Analysing your spending..."):
                        client = genai.Client(api_key=api_key)
                        response = client.models.generate_content(model=model_name, contents=prompt)
                    if response.text:
                        st.markdown(response.text)
                    else:
                        st.warning("The AI returned an empty response. Try again.")
                except Exception as exc:
                    st.error(f"Gemini request failed: {exc}")

st.divider()
st.caption("Privacy tip: use CSV exports and never enter your UPI PIN, OTP, card PIN, or payment-app password in this app.")
