import hashlib

import pandas as pd
import streamlit as st

import voter_parser as vp

st.set_page_config(page_title="Voter List Text to Excel", page_icon="📄", layout="wide")

st.markdown("""
    <style>
    .stButton>button, .stDownloadButton>button {
        background-color: #0066cc;
        color: white;
        font-weight: bold;
        border-radius: 0.5rem;
    }
    .stButton>button:hover, .stDownloadButton>button:hover { background-color: #0052a3; color: white; }
    h1 { color: #0066cc; }
    .subtitle { color: #666; font-size: 1.1rem; margin-bottom: 1rem; }
    </style>
""", unsafe_allow_html=True)

with st.sidebar:
    st.header("📖 How to Use")
    st.markdown("""
    1. **Copy the text** of the electoral roll PDF (Ctrl+A, Ctrl+C). English and
       Telugu (తెలుగు) rolls both work, including OCR'd text.
    2. **Paste** it in the box (or upload it as a `.txt` file).
    3. Click **Process Text**.
    4. Check the rows that have a note in the **Check** column.
    5. **Download** the Excel (or CSV) file.

    ### Columns
    - **S.No**: serial number in the roll
    - **Voter ID**: EPIC number
    - **Name**, **Relation** (Father / Husband / Mother / Other) and **Relation Name**
    - **House No**, **Age**, **Gender**
    - **Section**, **Part No**, **Page**
    - **Check**: what to verify for that row

    ### Why some rows say "verify voter ID"
    OCR'd text often prints a column's voter IDs away from their cards.
    Those IDs are matched by position, so give them a quick look against the PDF.
    """)


def _digest(text):
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


st.title("📄 Voter List Text to Excel")
st.markdown('<p class="subtitle">Paste text copied from an electoral roll PDF '
            '(English or Telugu) and download the voters as an Excel sheet.</p>', unsafe_allow_html=True)

pasted = st.text_area(
    "Paste the copied text from your PDF here:",
    height=300,
    placeholder="Copy all text from your PDF (Ctrl+A, Ctrl+C) and paste it here (Ctrl+V)...",
)
uploaded = st.file_uploader("...or upload the copied text as a .txt file", type=["txt"])

text = pasted or ""
if not text.strip() and uploaded is not None:
    text = uploaded.getvalue().decode("utf-8", errors="replace")

if st.session_state.get("source") not in (None, _digest(text)):
    st.session_state.pop("result", None)  # input changed: old result no longer applies
    st.session_state.pop("source", None)

if text.strip():
    st.success(f"✅ Text ready: **{len(text):,}** characters ({vp.detect_language(text)})")
    _, mid, _ = st.columns([1, 1, 1])
    with mid:
        if st.button("🔄 Process Text", width="stretch"):
            with st.spinner("⏳ Extracting voter details..."):
                st.session_state["result"] = vp.parse_voter_text(text)
                st.session_state["source"] = _digest(text)

result = st.session_state.get("result")
if result is not None:
    df = vp.to_dataframe(result.records)
    st.markdown("---")
    if df.empty:
        st.error("❌ No voter records found. Copy the voter-list pages "
                 "(they contain 'Name:' / 'ఓటరు పేరు') and try again.")
        for w in result.warnings:
            st.warning(w)
        st.stop()

    flagged = df["Check"] != ""
    st.subheader(f"📊 Extracted Voter Data ({len(df)} records)")
    st.caption(f"Format: {result.fmt} · Language: {result.language}")

    c1, c2, c3, c4, c5 = st.columns(5)
    total = result.metadata.get("Electors (total)")
    c1.metric("Voters extracted", len(df), help=f"The roll lists {total} electors." if total else None)
    c2.metric("Male", int((df["Gender"] == "Male").sum()))
    c3.metric("Female", int((df["Gender"] == "Female").sum()))
    c4.metric("Third gender", int((df["Gender"] == "Third Gender").sum()))
    c5.metric("Rows to check", int(flagged.sum()))

    if result.metadata:
        with st.expander("🗂️ Roll details (from the cover page)"):
            st.table(pd.DataFrame(list(result.metadata.items()), columns=["Item", "Value"]))
    for w in result.warnings:
        st.warning(w)
    if flagged.any():
        st.info("Rows with a note in the **Check** column need a quick look at the PDF. "
                "These rows are highlighted in the Excel file.")

    f1, f2 = st.columns([3, 1])
    search = f1.text_input("🔍 Search by Voter ID, name, relation or house number:", "")
    only_flagged = f2.checkbox("Only rows to check", value=False)
    view = df[flagged] if only_flagged else df
    if search:
        s = search.strip()
        mask = pd.Series(False, index=view.index)
        for col in ("Voter ID", "Name", "Relation Name", "House No"):
            mask |= view[col].astype(str).str.contains(s, case=False, na=False, regex=False)
        view = view[mask]
        st.write(f"Showing {len(view)} matching records")
    st.dataframe(view, width="stretch", height=450, hide_index=True)

    d1, d2 = st.columns(2)
    stem = f"voter_data_{len(df)}_records"
    with d1:
        st.download_button(
            label="⬇️ Download Excel File",
            data=vp.to_excel_bytes(result),
            file_name=f"{stem}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            width="stretch",
        )
    with d2:
        st.download_button(
            label="⬇️ Download CSV File",
            data=df.to_csv(index=False).encode("utf-8-sig"),  # BOM so Excel shows Telugu correctly
            file_name=f"{stem}.csv",
            mime="text/csv",
            width="stretch",
        )
