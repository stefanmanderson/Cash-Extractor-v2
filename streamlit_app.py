import streamlit as st
import fitz  # PyMuPDF
import re
import pandas as pd
import tempfile
from io import BytesIO

# --- Regex Patterns ---
NOTE_HEAD = re.compile(r"\n?\s*(\d+)\.\s*Kas dan Setara Kas", re.I)
NEXT_NOTE = re.compile(r"^\s*(\d+)\s*\.\s+", re.M)
DAY_MONTH = r"(?:\d{1,2}\s+(?:Januari|Februari|Maret|April|Mei|Juni|Juli|" \
            r"Agustus|September|Oktober|November|Desember|January|February|" \
            r"March|April|May|June|July|August|September|October|November|" \
            r"December))"
DATE_FULL = re.compile(DAY_MONTH + r"\s+\d{4}", re.I)
DATE_HALF = re.compile(DAY_MONTH + r"(\s*/\s*)?$", re.I)
NUM_RGX = re.compile(r"\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?")
BANK_CAPTION = re.compile(r"^(?:PT\s+)?[A-Z0-9&.'\- ()]*\bBANK\b.*", re.I)
TOTAL_RGX = re.compile(r"\b(total|jumlah)\b", re.I)
COMPOSITE_RGX = re.compile(r",\s*[^,]*\bdan\b", re.I)

CURRENCY_HINT = {
    "rupiah": "IDR", "us dollar": "USD", "dolar as": "USD",
    "peso": "PHP", "yen": "JPY", "euro": "EUR"
}

# --- Foreign bank normalization (add more as needed) ---
# Key: canonical display name  |  value: list of keywords to match (UPPER)
BANK_ALIASES = {
    "STANDARD CHARTERED BANK": ["STANDARD CHARTERED", "STANDCHART", "SCB"],
    "JPMORGAN CHASE BANK": ["JPMORGAN", "JP MORGAN", "J.P. MORGAN", "CHASE BANK"],
    "CITIBANK": ["CITIBANK", "CITICORP"],
    "HSBC": ["HSBC", "HONGKONG AND SHANGHAI BANKING"],
    "BANK OF AMERICA": ["BANK OF AMERICA", "BOFA", "BAML"],
    "BNP PARIBAS": ["BNP PARIBAS"],
    "DEUTSCHE BANK": ["DEUTSCHE BANK"],
    "UBS": ["UBS"],
    "CREDIT SUISSE": ["CREDIT SUISSE"],
    "MUFG BANK": ["MUFG", "BANK OF TOKYO-MITSUBISHI", "MITSUBISHI UFJ"],
    "MIZUHO BANK": ["MIZUHO"],
    "SUMITOMO MITSUI BANKING CORPORATION": ["SUMITOMO MITSUI", "SMBC"],
    "ANZ": ["ANZ", "AUSTRALIA AND NEW ZEALAND BANKING"],
    "UOB": ["UOB", "UNITED OVERSEAS BANK"],
    "OCBC": ["OCBC", "OVERSEA-CHINESE BANKING"],
    "DBS": ["DBS", "DEVELOPMENT BANK OF SINGAPORE"]
}

def is_amount(val: int) -> bool:
    return val >= 1_000

def company(doc):
    text = doc[0].get_text()
    m = re.search(r"(PT\s+[A-Z0-9 .,&()\"'-]+?\s+Tbk)", text, re.I)
    return m.group(1).title().strip() if m else "Unknown"

def extract_note_text(doc):
    buf, capturing, note_no = [], False, None
    for pg in doc:
        txt = pg.get_text("text")
        if not capturing:
            m = NOTE_HEAD.search(txt)
            if not m: 
                continue
            note_no, capturing = m.group(1), True
            txt = txt[m.start():]
        nxt = NEXT_NOTE.search(txt)
        if nxt and nxt.group(1) != note_no:
            buf.append(txt[: nxt.start()])
            break
        buf.append(txt)
    return "\n".join(buf)

def build_periods(txt):
    full = [m.group(0).title() for m in DATE_FULL.finditer(txt)]
    if len(full) >= 2:
        return full[:2]
    lines = [l.strip() for l in txt.splitlines() if l.strip()]
    halfs, years = [], []
    for l in lines[:60]:
        if DATE_HALF.match(l):
            halfs.append(DATE_HALF.match(l).group(0).replace("/", "").title())
        if (y := re.search(r"\b(20\d{2})\b", l)):
            years.append(y.group(1))
    if halfs and years:
        p0 = f"{halfs[0]} {years[0]}"
        p1 = f"{(halfs[1] if len(halfs)>1 else halfs[0])} {years[1] if len(years)>1 else years[0]}"
        return [p0, p1]
    return ["Current"]

def normalize_bank(raw_bank: str) -> str:
    """
    Normalize bank names to canonical display names.
    Keeps Indonesian/local banks as-is; maps foreign variants.
    """
    if raw_bank == "TOTAL":
        return raw_bank
    up = raw_bank.upper()
    # Clean common suffixes
    up = re.sub(r"\s*(TBK|PERSERO|T\.?B\.?K\.?)\b", "", up)
    up = up.replace(" ,", ",").strip()
    # Try alias mapping
    for canon, keys in BANK_ALIASES.items():
        for k in keys:
            if k in up:
                return canon
    # Otherwise, lightly tidy: collapse spaces and punctuation noise
    up = re.sub(r"\s+", " ", up)
    up = up.strip(" ,.;")
    return up

def parse_note(text):
    periods, currency, place = build_periods(text), "IDR", "cash_in_bank"
    rows = [ln.strip() for ln in text.splitlines() if ln.strip()]

    i = 0
    results = []
    while i < len(rows):
        ln = rows[i]
        low = ln.lower()

        if "deposito" in low or "time deposit" in low:
            place = "time_deposit"
        if "kas di bank" in low or "cash in banks" in low:
            place = "cash_in_bank"

        for kw, iso in CURRENCY_HINT.items():
            if kw in low:
                currency = iso

        if BANK_CAPTION.match(ln) or TOTAL_RGX.search(ln) or COMPOSITE_RGX.search(ln):
            bank_raw = "TOTAL" if TOTAL_RGX.search(ln) or COMPOSITE_RGX.search(ln) else \
                       re.sub(r"\s*(\(PERSERO\))?\s*TBK", "", ln, flags=re.I).upper()
            bank = normalize_bank(bank_raw)

            amounts = []
            clean = re.sub(r"\([^)]*\)", "", ln)
            for m in NUM_RGX.findall(clean):
                v = int(re.sub(r"[^\d]", "", m))
                if is_amount(v): 
                    amounts.append(v)
                if len(amounts) == 2: 
                    break

            j = i + 1
            while j < len(rows) and len(amounts) < 2:
                if NUM_RGX.fullmatch(rows[j]):
                    v = int(re.sub(r"[^\d]", "", rows[j]))
                    if is_amount(v): 
                        amounts.append(v)
                elif BANK_CAPTION.match(rows[j]) or TOTAL_RGX.search(rows[j]) or COMPOSITE_RGX.search(rows[j]):
                    dup = re.sub(r"\s*(\(PERSERO\))?\s*TBK", "", rows[j], flags=re.I).upper()
                    dup = normalize_bank(dup)
                    if dup.strip(",.") == bank.strip(",."):
                        j += 1
                        continue
                    break
                j += 1

            for idx, amt in enumerate(amounts[:2]):
                results.append(dict(
                    period=periods[idx] if idx < len(periods) else periods[0],
                    bank=bank,
                    currency=currency,
                    placement_type=place,
                    amount=amt
                ))
            i = j
            continue
        i += 1

    # De-duplicate
    uniq, seen = [], set()
    for r in results:
        key = (r['period'], r['bank'], r['amount'], r['placement_type'], r['currency'])
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    return uniq

def process(file):
    doc = fitz.open(stream=file.read(), filetype="pdf")
    note = extract_note_text(doc)
    data = parse_note(note)
    comp = company(doc)
    for r in data:
        r["company"] = comp
    df = pd.DataFrame(data)
    # Ensure column order
    if not df.empty:
        df = df[["company", "period", "bank", "currency", "placement_type", "amount"]]
    return df

def build_summary(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    grp = (df.groupby(["bank", "period", "currency", "placement_type"], as_index=False)
             .agg(amount=("amount", "sum")))
    # Sort for nice display
    grp = grp.sort_values(["period", "bank", "placement_type", "currency"]).reset_index(drop=True)
    return grp

def to_excel_bytes(details: pd.DataFrame, summary: pd.DataFrame) -> bytes:
    bio = BytesIO()
    with pd.ExcelWriter(bio, engine="openpyxl") as writer:
        summary.to_excel(writer, index=False, sheet_name="Summary")
        details.to_excel(writer, index=False, sheet_name="Details")
    bio.seek(0)
    return bio.read()

# --- Streamlit App ---
st.set_page_config(page_title="Kas & Setara Kas Extractor", layout="wide")
st.title("📊 Ekstraksi Kas & Setara Kas dari Laporan Keuangan (PDF)")
st.caption("Menormalkan bank asing (Standard Chartered, JPMorgan, dsb.), menampilkan ringkasan per Bank • Periode • Mata Uang • Produk, dan ekspor 2 sheet (Summary + Details).")

uploaded_file = st.file_uploader("Pilih file PDF", type="pdf")

if uploaded_file is not None:
    with st.spinner("🔍 Memproses file..."):
        df_details = process(uploaded_file)
        st.success("✅ Ekstraksi selesai!")

    if df_details.empty:
        st.warning("Tidak ada data yang berhasil diekstrak dari catatan 'Kas dan Setara Kas'.")
    else:
        # Build summary
        df_summary = build_summary(df_details)

        # --- Layout: Summary (left) | Details (right) ---
        col1, col2 = st.columns(2)

        with col1:
            st.subheader("📑 Summary (Bank • Period • Currency • Product)")
            st.dataframe(df_summary, use_container_width=True, hide_index=True)

        with col2:
            st.subheader("🔎 Details (Per entri)")
            st.dataframe(df_details, use_container_width=True, hide_index=True)

        # Simple visualization: Top banks by total amount (current period if 2 exist)
        st.subheader("📈 Visualisasi: Top Bank by Amount")
        # pick latest-looking period string (naively last after sorting)
        latest_period = sorted(df_summary["period"].unique())[-1]
        top_latest = (df_summary[df_summary["period"] == latest_period]
                        .groupby("bank", as_index=False)["amount"].sum()
                        .sort_values("amount", ascending=False).head(15))
        st.caption(f"Periode: {latest_period}")
        st.bar_chart(data=top_latest, x="bank", y="amount")

        # Download Excel (2 sheets)
        xlsx_bytes = to_excel_bytes(details=df_details, summary=df_summary)
        st.download_button(
            label="⬇️ Unduh Excel (Summary + Details)",
            data=xlsx_bytes,
            file_name="kas_setara_kas_summary_details.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
