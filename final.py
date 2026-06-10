import streamlit as st
import pandas as pd
import requests
import zipfile
import xml.etree.ElementTree as ET
from io import BytesIO
from datetime import datetime
import plotly.express as px


# =========================================================
# 0. 기본 설정
# =========================================================

st.set_page_config(
    page_title="기업 재무 건강 점수 대시보드",
    page_icon="📊",
    layout="wide"
)

DART_BASE_URL = "https://opendart.fss.or.kr/api"


# =========================================================
# 1. 보조 함수
# =========================================================

def to_number(value):
    if value is None:
        return None

    value = str(value).replace(",", "").strip()

    if value in ["", "-", "nan", "None"]:
        return None

    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return None


def safe_divide(a, b):
    if a is None or b is None:
        return None
    if pd.isna(a) or pd.isna(b):
        return None
    if b == 0:
        return None
    return a / b


def format_amount(value):
    if value is None or pd.isna(value):
        return "데이터 없음"
    return f"{value / 100000000:,.0f}억 원"


def format_percent(value):
    if value is None or pd.isna(value):
        return "계산 불가"
    return f"{value * 100:.2f}%"


def calculate_cagr(start_value, end_value, years):
    if start_value is None or end_value is None:
        return None
    if pd.isna(start_value) or pd.isna(end_value):
        return None
    if start_value <= 0 or end_value <= 0:
        return None
    if years <= 0:
        return None

    return (end_value / start_value) ** (1 / years) - 1


def clamp(value, min_value, max_value):
    return max(min_value, min(value, max_value))


def linear_score_higher_better(value, min_value, target_value, max_score):
    """
    값이 클수록 좋은 지표용 점수 공식.
    value <= min_value: 0점
    value >= target_value: max_score
    그 사이: 선형 보간
    """
    if value is None or pd.isna(value):
        return 0

    ratio = (value - min_value) / (target_value - min_value)
    score = max_score * clamp(ratio, 0, 1)
    return round(score, 1)


def linear_score_lower_better(value, good_value, bad_value, max_score):
    """
    값이 낮을수록 좋은 지표용 점수 공식.
    value <= good_value: max_score
    value >= bad_value: 0점
    그 사이: 선형 보간
    """
    if value is None or pd.isna(value):
        return 0

    ratio = (bad_value - value) / (bad_value - good_value)
    score = max_score * clamp(ratio, 0, 1)
    return round(score, 1)


def linear_penalty(value, safe_value, danger_value, max_penalty, higher_is_risk=True):
    """
    위험 신호 감점 공식.
    위험 정도가 커질수록 감점이 커지도록 선형 계산.
    """
    if value is None or pd.isna(value):
        return 0

    if higher_is_risk:
        ratio = (value - safe_value) / (danger_value - safe_value)
    else:
        ratio = (safe_value - value) / (safe_value - danger_value)

    penalty = max_penalty * clamp(ratio, 0, 1)
    return round(penalty, 1)


# =========================================================
# 2. DART API 함수
# =========================================================

@st.cache_data(show_spinner=False)
def load_corp_codes(api_key):
    url = f"{DART_BASE_URL}/corpCode.xml"
    params = {"crtfc_key": api_key}

    response = requests.get(url, params=params, timeout=20)

    if response.status_code != 200:
        return {
            "error": True,
            "message": f"기업 고유번호 목록 요청에 실패했습니다. HTTP 상태 코드: {response.status_code}"
        }

    try:
        zip_file = zipfile.ZipFile(BytesIO(response.content))
    except zipfile.BadZipFile:
        return {
            "error": True,
            "message": (
                "기업코드 파일을 읽지 못했습니다. "
                "API Key가 잘못되었거나 아직 활성화되지 않았을 수 있습니다."
            )
        }

    try:
        xml_data = zip_file.read("CORPCODE.xml")
        root = ET.fromstring(xml_data)
    except Exception:
        return {
            "error": True,
            "message": "기업코드 XML 파일을 해석하지 못했습니다."
        }

    corp_list = []

    for item in root.findall("list"):
        corp_code = item.findtext("corp_code")
        corp_name = item.findtext("corp_name")
        stock_code = item.findtext("stock_code")
        modify_date = item.findtext("modify_date")

        if stock_code is not None and stock_code.strip() != "":
            corp_list.append({
                "corp_code": corp_code,
                "corp_name": corp_name,
                "stock_code": stock_code,
                "modify_date": modify_date
            })

    corp_df = pd.DataFrame(corp_list)

    return {
        "error": False,
        "data": corp_df
    }


def search_company(corp_df, company_name):
    """
    기업명을 정확히 입력해야 검색되도록 하는 함수.
    단, 영어 대소문자는 구분하지 않는다.
    예: SK하이닉스, sk하이닉스 모두 허용
    """
    company_name = company_name.strip()

    matched = corp_df[
        corp_df["corp_name"].str.lower() == company_name.lower()
    ]

    return matched


def get_financial_statement(api_key, corp_code, year, fs_div):
    url = f"{DART_BASE_URL}/fnlttSinglAcnt.json"

    params = {
        "crtfc_key": api_key,
        "corp_code": corp_code,
        "bsns_year": str(year),
        "reprt_code": "11011",
        "fs_div": fs_div
    }

    try:
        response = requests.get(url, params=params, timeout=20)
        data = response.json()
    except Exception:
        return pd.DataFrame()

    if data.get("status") != "000":
        return pd.DataFrame()

    return pd.DataFrame(data.get("list", []))


def get_recent_financials(api_key, corp_code, year_count=5):
    current_year = datetime.now().year

    years = list(range(current_year - year_count - 2, current_year))
    years = sorted(years)

    all_data = []

    for year in years:
        df = get_financial_statement(api_key, corp_code, year, "CFS")

        if df.empty:
            df = get_financial_statement(api_key, corp_code, year, "OFS")

        if not df.empty:
            df["year"] = year
            all_data.append(df)

    if len(all_data) == 0:
        return pd.DataFrame()

    return pd.concat(all_data, ignore_index=True)


# =========================================================
# 3. 재무 항목 추출 함수
# =========================================================

def find_account_value(df, year, account_keywords, statement_type=None):
    year_df = df[df["year"] == year].copy()

    if statement_type is not None and "sj_div" in year_df.columns:
        year_df = year_df[year_df["sj_div"] == statement_type]

    if year_df.empty:
        return None

    for keyword in account_keywords:
        matched = year_df[
            year_df["account_nm"].astype(str).str.contains(keyword, na=False, regex=True)
        ]

        if not matched.empty:
            return to_number(matched.iloc[0].get("thstrm_amount"))

    return None


def make_summary_table(raw_df):
    years = sorted(raw_df["year"].unique())

    rows = []

    for year in years:
        revenue = find_account_value(
            raw_df,
            year,
            ["^매출액$", "매출액", "수익\\(매출액\\)", "영업수익", "매출"],
            "IS"
        )

        operating_income = find_account_value(
            raw_df,
            year,
            ["영업이익", "영업손실"],
            "IS"
        )

        net_income = find_account_value(
            raw_df,
            year,
            ["당기순이익", "당기순손실"],
            "IS"
        )

        total_assets = find_account_value(
            raw_df,
            year,
            ["자산총계"],
            "BS"
        )

        total_liabilities = find_account_value(
            raw_df,
            year,
            ["부채총계"],
            "BS"
        )

        total_equity = find_account_value(
            raw_df,
            year,
            ["자본총계"],
            "BS"
        )

        current_assets = find_account_value(
            raw_df,
            year,
            ["유동자산"],
            "BS"
        )

        current_liabilities = find_account_value(
            raw_df,
            year,
            ["유동부채"],
            "BS"
        )

        rows.append({
            "연도": year,
            "매출액": revenue,
            "영업이익": operating_income,
            "당기순이익": net_income,
            "자산총계": total_assets,
            "부채총계": total_liabilities,
            "자본총계": total_equity,
            "유동자산": current_assets,
            "유동부채": current_liabilities
        })

    summary = pd.DataFrame(rows)

    summary["영업이익률"] = summary.apply(
        lambda x: safe_divide(x["영업이익"], x["매출액"]),
        axis=1
    )

    summary["순이익률"] = summary.apply(
        lambda x: safe_divide(x["당기순이익"], x["매출액"]),
        axis=1
    )

    summary["ROE"] = summary.apply(
        lambda x: safe_divide(x["당기순이익"], x["자본총계"]),
        axis=1
    )

    summary["ROA"] = summary.apply(
        lambda x: safe_divide(x["당기순이익"], x["자산총계"]),
        axis=1
    )

    summary["부채비율"] = summary.apply(
        lambda x: safe_divide(x["부채총계"], x["자본총계"]),
        axis=1
    )

    summary["자기자본비율"] = summary.apply(
        lambda x: safe_divide(x["자본총계"], x["자산총계"]),
        axis=1
    )

    summary["유동비율"] = summary.apply(
        lambda x: safe_divide(x["유동자산"], x["유동부채"]),
        axis=1
    )

    return summary


# =========================================================
# 4. 점수 계산 함수
# =========================================================

def calculate_financial_score(summary):
    latest = summary.iloc[-1]

    details = {
        "수익성": [],
        "안정성": [],
        "성장성": [],
        "위험 신호": []
    }

    # 수익성 25점
    op_margin_score = linear_score_higher_better(
        latest["영업이익률"], 0.00, 0.30, 8
    )
    details["수익성"].append(
        f"영업이익률 점수: {op_margin_score}점 / 8점. "
        f"공식: 영업이익률 ÷ 30% × 8점. "
        f"영업이익률은 매출에서 영업이익을 얼마나 남기는지를 보여주므로 수익성 평가에 사용했습니다. "
        f"30% 이상을 만점 기준으로 설정하여 매우 높은 수익성을 보이는 기업만 만점에 가깝게 평가되도록 했습니다."
    )

    net_margin_score = linear_score_higher_better(
        latest["순이익률"], 0.00, 0.20, 6
    )
    details["수익성"].append(
        f"순이익률 점수: {net_margin_score}점 / 6점. "
        f"공식: 순이익률 ÷ 20% × 6점. "
        f"순이익률은 최종적으로 기업에 남는 이익의 비율이므로 수익성 평가에 반영했습니다. "
        f"20% 이상을 만점 기준으로 설정하여 일시적인 흑자만으로 높은 점수를 받지 않도록 했습니다."
    )

    roe_score = linear_score_higher_better(
        latest["ROE"], 0.00, 0.25, 6
    )
    details["수익성"].append(
        f"ROE 점수: {roe_score}점 / 6점. "
        f"공식: ROE ÷ 25% × 6점. "
        f"ROE는 자기자본을 활용해 얼마나 많은 순이익을 냈는지 보여주는 자본 효율성 지표입니다. "
        f"25% 이상을 만점 기준으로 설정하여 자본 효율성이 매우 높은 기업만 높은 점수를 받도록 했습니다."
    )

    roa_score = linear_score_higher_better(
        latest["ROA"], 0.00, 0.15, 5
    )
    details["수익성"].append(
        f"ROA 점수: {roa_score}점 / 5점. "
        f"공식: ROA ÷ 15% × 5점. "
        f"ROA는 기업이 보유한 전체 자산을 얼마나 효율적으로 활용했는지 보여줍니다. "
        f"15% 이상을 만점 기준으로 설정하여 자산 효율성이 매우 높은 경우에만 만점에 가깝게 평가되도록 했습니다."
    )

    profitability_score = round(
        op_margin_score + net_margin_score + roe_score + roa_score, 1
    )

    # 안정성 25점
    debt_score = linear_score_lower_better(
        latest["부채비율"], 0.30, 2.00, 10
    )
    details["안정성"].append(
        f"부채비율 점수: {debt_score}점 / 10점. "
        f"공식: (200% - 부채비율) ÷ (200% - 30%) × 10점. "
        f"부채비율은 자기자본 대비 부채 부담을 보여주므로 낮을수록 안정성이 높다고 보았습니다. "
        f"30% 이하를 만점 기준으로 설정하여 매우 보수적인 재무구조를 가진 기업만 만점에 가깝게 평가되도록 했습니다."
    )

    equity_score = linear_score_higher_better(
        latest["자기자본비율"], 0.20, 0.80, 7
    )
    details["안정성"].append(
        f"자기자본비율 점수: {equity_score}점 / 7점. "
        f"공식: (자기자본비율 - 20%) ÷ (80% - 20%) × 7점. "
        f"자기자본비율은 자산 중 자기자본으로 조달된 비중을 보여줍니다. "
        f"80% 이상을 만점 기준으로 설정하여 외부 부채 의존도가 매우 낮은 기업만 높은 점수를 받도록 했습니다."
    )

    current_score = linear_score_higher_better(
        latest["유동비율"], 1.00, 3.00, 8
    )
    details["안정성"].append(
        f"유동비율 점수: {current_score}점 / 8점. "
        f"공식: (유동비율 - 100%) ÷ (300% - 100%) × 8점. "
        f"유동비율은 단기 부채를 갚을 수 있는 단기 지급능력을 보여줍니다. "
        f"300% 이상을 만점 기준으로 설정하여 단기 지급능력이 매우 우수한 경우에만 만점에 가깝게 평가되도록 했습니다."
    )

    stability_score = round(
        debt_score + equity_score + current_score, 1
    )

    # 성장성 25점
    growth_score = 0

    if len(summary) >= 2:
        first = summary.iloc[0]
        last = summary.iloc[-1]
        years_gap = int(last["연도"] - first["연도"])

        revenue_cagr = calculate_cagr(first["매출액"], last["매출액"], years_gap)
        operating_cagr = calculate_cagr(first["영업이익"], last["영업이익"], years_gap)
        net_cagr = calculate_cagr(first["당기순이익"], last["당기순이익"], years_gap)

        revenue_cagr_score = linear_score_higher_better(
            revenue_cagr, 0.00, 0.20, 8
        )
        details["성장성"].append(
            f"매출액 CAGR 점수: {revenue_cagr_score}점 / 8점. "
            f"공식: 매출액 CAGR ÷ 20% × 8점. "
            f"매출액 CAGR은 기업의 외형이 장기간 성장했는지를 보여줍니다. "
            f"20% 이상을 만점 기준으로 설정하여 높은 성장세를 보이는 기업만 만점에 가깝게 평가되도록 했습니다."
        )

        operating_cagr_score = linear_score_higher_better(
            operating_cagr, 0.00, 0.20, 8
        )
        details["성장성"].append(
            f"영업이익 CAGR 점수: {operating_cagr_score}점 / 8점. "
            f"공식: 영업이익 CAGR ÷ 20% × 8점. "
            f"영업이익 CAGR은 본업 이익이 장기간 성장했는지를 보여줍니다. "
            f"20% 이상을 만점 기준으로 설정하여 이익 성장성이 매우 높은 기업만 높은 점수를 받도록 했습니다."
        )

        net_cagr_score = linear_score_higher_better(
            net_cagr, 0.00, 0.20, 6
        )
        details["성장성"].append(
            f"당기순이익 CAGR 점수: {net_cagr_score}점 / 6점. "
            f"공식: 당기순이익 CAGR ÷ 20% × 6점. "
            f"당기순이익 CAGR은 최종 이익이 장기적으로 증가했는지를 보여줍니다. "
            f"20% 이상을 만점 기준으로 설정하여 최종 이익 성장성이 매우 높은 경우에만 높은 점수를 부여했습니다."
        )

        if len(summary) >= 3:
            recent3 = summary.tail(3).copy()
            recent3["매출증가율"] = recent3["매출액"].pct_change()
            avg_recent_growth = recent3["매출증가율"].mean()

            trend_score = linear_score_higher_better(
                avg_recent_growth, 0.00, 0.15, 3
            )
            details["성장성"].append(
                f"최근 매출 추세 점수: {trend_score}점 / 3점. "
                f"공식: 최근 평균 매출증가율 ÷ 15% × 3점. "
                f"최근 흐름을 반영하기 위해 CAGR과 별도로 최근 3년 평균 매출증가율을 사용했습니다. "
                f"15% 이상을 만점 기준으로 설정하여 최근 성장세가 뚜렷한 기업만 높은 점수를 받도록 했습니다."
            )
        else:
            trend_score = 0
            details["성장성"].append(
                "최근 매출 추세 점수: 0점 / 3점. 최근 3년 데이터가 부족하여 점수를 부여하지 않았습니다."
            )

        growth_score = round(
            revenue_cagr_score + operating_cagr_score + net_cagr_score + trend_score,
            1
        )
    else:
        details["성장성"].append(
            "성장성 점수: 0점. 성장성을 계산하기 위한 연도별 데이터가 부족합니다."
        )

    # 위험 신호 25점
    risk_score = 25
    total_penalty = 0

    if len(summary) >= 3:
        recent3 = summary.tail(3)
        first_op = recent3.iloc[0]["영업이익"]
        last_op = recent3.iloc[-1]["영업이익"]

        if first_op is not None and last_op is not None and pd.notna(first_op) and pd.notna(last_op) and first_op > 0:
            op_decline_rate = (first_op - last_op) / abs(first_op)
            op_decline_penalty = linear_penalty(
                op_decline_rate, 0.00, 0.30, 7, higher_is_risk=True
            )
        else:
            op_decline_penalty = 0

        total_penalty += op_decline_penalty
        details["위험 신호"].append(
            f"영업이익 감소 위험 감점: -{op_decline_penalty}점 / 최대 -7점. "
            f"공식: 영업이익 감소율이 0%에서 30%로 커질수록 최대 7점까지 감점. "
            f"영업이익 감소는 본업의 수익 창출력이 약화되는 신호일 수 있어 위험 요소로 반영했습니다."
        )

    latest_net_income = latest["당기순이익"]
    latest_revenue = latest["매출액"]

    if latest_net_income is not None and latest_revenue is not None and pd.notna(latest_net_income) and pd.notna(latest_revenue):
        if latest_net_income < 0 and latest_revenue > 0:
            loss_ratio = abs(latest_net_income) / latest_revenue
            net_loss_penalty = linear_penalty(
                loss_ratio, 0.00, 0.05, 6, higher_is_risk=True
            )
        else:
            net_loss_penalty = 0
    else:
        net_loss_penalty = 0

    total_penalty += net_loss_penalty
    details["위험 신호"].append(
        f"당기순이익 적자 위험 감점: -{net_loss_penalty}점 / 최대 -6점. "
        f"공식: 순손실 규모가 매출액의 0%에서 5%로 커질수록 최대 6점까지 감점. "
        f"단순 적자 여부뿐 아니라 적자 규모를 반영하기 위해 매출 대비 순손실 비율을 사용했습니다."
    )

    debt_penalty = linear_penalty(
        latest["부채비율"], 1.00, 2.50, 5, higher_is_risk=True
    )
    total_penalty += debt_penalty
    details["위험 신호"].append(
        f"부채비율 위험 감점: -{debt_penalty}점 / 최대 -5점. "
        f"공식: 부채비율이 100%에서 250%로 높아질수록 최대 5점까지 감점. "
        f"부채비율이 높을수록 재무 부담이 커질 수 있으므로 위험 신호에 반영했습니다."
    )

    current_penalty = linear_penalty(
        latest["유동비율"], 1.50, 0.80, 5, higher_is_risk=False
    )
    total_penalty += current_penalty
    details["위험 신호"].append(
        f"유동비율 위험 감점: -{current_penalty}점 / 최대 -5점. "
        f"공식: 유동비율이 150%에서 80%로 낮아질수록 최대 5점까지 감점. "
        f"유동비율이 낮으면 단기 부채를 갚을 여력이 약할 수 있어 위험 요소로 보았습니다."
    )

    if len(summary) >= 2:
        prev = summary.iloc[-2]

        if (
            pd.notna(latest["매출액"])
            and pd.notna(prev["매출액"])
            and pd.notna(latest["영업이익"])
            and pd.notna(prev["영업이익"])
            and latest["매출액"] > prev["매출액"]
            and latest["영업이익"] < prev["영업이익"]
            and prev["매출액"] != 0
            and prev["영업이익"] != 0
        ):
            revenue_growth = (latest["매출액"] - prev["매출액"]) / abs(prev["매출액"])
            op_decrease = (prev["영업이익"] - latest["영업이익"]) / abs(prev["영업이익"])
            mismatch_intensity = revenue_growth + op_decrease

            mismatch_penalty = linear_penalty(
                mismatch_intensity, 0.00, 0.30, 4, higher_is_risk=True
            )
        else:
            mismatch_penalty = 0
    else:
        mismatch_penalty = 0

    total_penalty += mismatch_penalty
    details["위험 신호"].append(
        f"매출 증가에도 영업이익 감소 감점: -{mismatch_penalty}점 / 최대 -4점. "
        f"공식: 매출 증가율과 영업이익 감소율을 합산한 값이 커질수록 최대 4점까지 감점. "
        f"매출은 늘었지만 이익이 줄어드는 경우 외형 성장에 비해 수익성이 악화될 수 있어 반영했습니다."
    )

    risk_score = round(max(25 - total_penalty, 0), 1)

    total_score = round(
        profitability_score + stability_score + growth_score + risk_score,
        1
    )

    scores = {
        "수익성": profitability_score,
        "안정성": stability_score,
        "성장성": growth_score,
        "위험 신호": risk_score,
        "총점": total_score
    }

    return scores, details


# =========================================================
# 5. 기업 분석 함수
# =========================================================

def analyze_company(api_key, corp_df, company_name):
    matched_companies = search_company(corp_df, company_name)

    if matched_companies.empty:
        return {
            "error": True,
            "message": (
                f"'{company_name}'와 정확히 일치하는 상장기업명을 찾을 수 없습니다. "
                "기업명을 더 정확히 입력해 주세요. "
                "예: 삼성전자, SK하이닉스, LG전자. "
                "우리가 흔히 사용하는 이름과 DART에 등록된 정식 기업명이 다를 수 있습니다. "
                "예: 현대차 → 현대자동차"
            )
        }

    selected_row = matched_companies.iloc[0]

    corp_code = selected_row["corp_code"]
    corp_name = selected_row["corp_name"]
    stock_code = selected_row["stock_code"]

    raw_df = get_recent_financials(api_key, corp_code, year_count=5)

    if raw_df.empty:
        return {
            "error": True,
            "message": f"{corp_name}의 재무제표 데이터를 불러오지 못했습니다. 사업보고서 공시 여부를 확인해 주세요."
        }

    summary = make_summary_table(raw_df)

    summary = summary.dropna(
        subset=["매출액", "영업이익", "당기순이익", "자산총계", "부채총계", "자본총계"],
        how="all"
    )

    if summary.empty:
        return {
            "error": True,
            "message": f"{corp_name}의 분석 가능한 주요 재무 항목을 찾지 못했습니다."
        }

    summary = summary.tail(5)

    scores, details = calculate_financial_score(summary)

    return {
        "error": False,
        "corp_name": corp_name,
        "stock_code": stock_code,
        "summary": summary,
        "raw_df": raw_df,
        "scores": scores,
        "details": details
    }


# =========================================================
# 6. 화면 출력 함수
# =========================================================

def show_intro():
    st.title("📊 DART API 기반 기업 재무 건강 점수 대시보드")

    st.write(
        "기업명을 입력하면 OpenDART API로 최근 재무제표를 수집하고, "
        "수익성·안정성·성장성·위험 신호를 공식 기반으로 점수화하여 보여줍니다."
    )

    st.info(
        "이 프로그램의 점수는 투자 추천이 아니라, 재무제표 수치를 기준으로 계산한 재무 건강 점수입니다."
    )

    st.markdown(
        """
        **OpenDART API Key 안내**

        이 프로그램을 실행하려면 OpenDART API 인증키가 필요합니다.  
        OpenDART 공식 사이트에서 무료로 신청할 수 있으며, 회원가입 후 인증키 신청 메뉴에서 바로 발급받을 수 있습니다.

        OpenDART 사이트: https://opendart.fss.or.kr
        """
    )


def show_financial_metrics(result):
    summary = result["summary"]
    latest = summary.iloc[-1]

    st.header("1. 재무지표 보기")

    # =====================================================
    # 최근 연도 핵심 재무지표 요약
    # =====================================================

    st.subheader("최근 연도 핵심 재무지표 요약")

    st.markdown("### 매출 및 이익 요소")
    col1, col2, col3 = st.columns(3)

    with col1:
        st.metric("매출액", format_amount(latest["매출액"]))
    with col2:
        st.metric("영업이익", format_amount(latest["영업이익"]))
    with col3:
        st.metric("당기순이익", format_amount(latest["당기순이익"]))

    st.markdown("### 자산 및 자본 구조 요소")
    col4, col5, col6 = st.columns(3)

    with col4:
        st.metric("자산총계", format_amount(latest["자산총계"]))
    with col5:
        st.metric("부채총계", format_amount(latest["부채총계"]))
    with col6:
        st.metric("자본총계", format_amount(latest["자본총계"]))

    st.markdown("### 수익성 및 안정성 비율 요소")
    col7, col8, col9 = st.columns(3)

    with col7:
        st.metric("영업이익률", format_percent(latest["영업이익률"]))
    with col8:
        st.metric("ROE", format_percent(latest["ROE"]))
    with col9:
        st.metric("부채비율", format_percent(latest["부채비율"]))

    # =====================================================
    # 연도별 재무지표 표
    # =====================================================

    st.subheader("연도별 재무지표 표")

    display_df = summary.copy()

    money_cols = [
        "매출액", "영업이익", "당기순이익",
        "자산총계", "부채총계", "자본총계",
        "유동자산", "유동부채"
    ]

    percent_cols = [
        "영업이익률", "순이익률", "ROE", "ROA",
        "부채비율", "자기자본비율", "유동비율"
    ]

    for col in money_cols:
        display_df[col] = display_df[col].apply(format_amount)

    for col in percent_cols:
        display_df[col] = display_df[col].apply(format_percent)

    st.dataframe(display_df, use_container_width=True)

    st.subheader("선택한 재무지표 그래프")

    graph_options = [
        "매출액", "영업이익", "당기순이익",
        "자산총계", "부채총계", "자본총계",
        "유동자산", "유동부채",
        "영업이익률", "순이익률", "ROE", "ROA",
        "부채비율", "자기자본비율", "유동비율"
    ]

    selected_metric = st.selectbox(
        "그래프로 확인할 재무지표를 선택하세요.",
        graph_options
    )

    chart_df = summary[["연도", selected_metric]].copy()

    fig = px.line(
        chart_df,
        x="연도",
        y=selected_metric,
        markers=True,
        title=f"{selected_metric} 추이"
    )

    st.plotly_chart(fig, use_container_width=True)


def show_score_analysis(result):
    scores = result["scores"]
    details = result["details"]

    st.header("2. 지표 분석 보기")

    col1, col2, col3, col4, col5 = st.columns(5)

    with col1:
        st.metric("수익성", f"{scores['수익성']:.1f} / 25")
    with col2:
        st.metric("안정성", f"{scores['안정성']:.1f} / 25")
    with col3:
        st.metric("성장성", f"{scores['성장성']:.1f} / 25")
    with col4:
        st.metric("위험 신호", f"{scores['위험 신호']:.1f} / 25")
    with col5:
        st.metric("총점", f"{scores['총점']:.1f} / 100")

    score_df = pd.DataFrame({
        "분야": ["수익성", "안정성", "성장성", "위험 신호"],
        "점수": [
            scores["수익성"],
            scores["안정성"],
            scores["성장성"],
            scores["위험 신호"]
        ]
    })

    fig_score = px.bar(
        score_df,
        x="분야",
        y="점수",
        text="점수",
        title="분야별 재무 건강 점수"
    )

    fig_score.update_yaxes(range=[0, 25])
    fig_score.update_traces(texttemplate="%{text:.1f}")

    st.plotly_chart(fig_score, use_container_width=True)

    st.subheader("점수 산출 근거")

    selected_area = st.selectbox(
        "설명을 확인할 요소를 선택하세요.",
        ["수익성", "안정성", "성장성", "위험 신호"]
    )

    st.write(f"### {selected_area} 점수 설명")

    for explanation in details[selected_area]:
        st.write("- " + explanation)


def show_company_comparison(api_key, corp_df, main_result):
    st.header("3. 다른 기업과 비교하기")

    st.write(
        "비교할 기업명을 정확히 입력하면 현재 선택 기업과 비교 기업의 재무 건강 점수를 나란히 보여줍니다."
    )

    compare_name = st.text_input(
        "비교할 기업명 입력",
        placeholder="예: SK하이닉스, LG전자, 삼성전기"
    )

    compare_button = st.button("다른 기업과 비교하기")

    if compare_button:
        if compare_name.strip() == "":
            st.warning("비교할 기업명을 입력하세요.")
            return

        with st.spinner(f"{compare_name} 데이터를 불러오는 중입니다..."):
            compare_result = analyze_company(api_key, corp_df, compare_name)

        if compare_result.get("error"):
            st.warning(compare_result["message"])
            st.info("비교할 기업명도 DART에 등록된 상장기업명과 정확히 일치해야 합니다.")
            return

        st.session_state.compare_result = compare_result

    if "compare_result" not in st.session_state:
        st.info("비교할 기업명을 입력한 뒤 버튼을 누르세요.")
        return

    compare_result = st.session_state.compare_result

    main_scores = main_result["scores"]
    compare_scores = compare_result["scores"]

    st.subheader(
        f"{main_result['corp_name']} vs {compare_result['corp_name']}"
    )

    comparison_df = pd.DataFrame({
        "항목": ["수익성", "안정성", "성장성", "위험 신호", "총점"],
        main_result["corp_name"]: [
            main_scores["수익성"],
            main_scores["안정성"],
            main_scores["성장성"],
            main_scores["위험 신호"],
            main_scores["총점"]
        ],
        compare_result["corp_name"]: [
            compare_scores["수익성"],
            compare_scores["안정성"],
            compare_scores["성장성"],
            compare_scores["위험 신호"],
            compare_scores["총점"]
        ]
    })

    st.dataframe(comparison_df, use_container_width=True)

    comparison_long = comparison_df.melt(
        id_vars="항목",
        value_vars=[main_result["corp_name"], compare_result["corp_name"]],
        var_name="기업",
        value_name="점수"
    )

    fig = px.bar(
        comparison_long,
        x="항목",
        y="점수",
        color="기업",
        barmode="group",
        text="점수",
        title="기업별 재무 건강 점수 비교"
    )

    fig.update_traces(texttemplate="%{text:.1f}")

    st.plotly_chart(fig, use_container_width=True)

    st.subheader("간단 비교 해석")

    for area in ["수익성", "안정성", "성장성", "위험 신호", "총점"]:
        main_score = main_scores[area]
        compare_score = compare_scores[area]

        if main_score > compare_score:
            diff = main_score - compare_score
            st.write(
                f"- {area}: {main_result['corp_name']} {main_score:.1f}점 "
                f"> {compare_result['corp_name']} {compare_score:.1f}점 "
                f"(차이 {diff:.1f}점)"
            )
        elif main_score < compare_score:
            diff = compare_score - main_score
            st.write(
                f"- {area}: {main_result['corp_name']} {main_score:.1f}점 "
                f"< {compare_result['corp_name']} {compare_score:.1f}점 "
                f"(차이 {diff:.1f}점)"
            )
        else:
            st.write(
                f"- {area}: {main_result['corp_name']} {main_score:.1f}점 "
                f"= {compare_result['corp_name']} {compare_score:.1f}점"
            )


# =========================================================
# 7. 메인 실행
# =========================================================

show_intro()

if "main_result" not in st.session_state:
    st.session_state.main_result = None

if "corp_df" not in st.session_state:
    st.session_state.corp_df = None

if "api_key" not in st.session_state:
    st.session_state.api_key = None

st.sidebar.header("입력 정보")

api_key = st.sidebar.text_input(
    "OpenDART API Key",
    type="password",
    placeholder="발급받은 API Key를 입력하세요"
)

company_name = st.sidebar.text_input(
    "분석할 기업명",
    placeholder="예: 삼성전자"
)

analyze_button = st.sidebar.button("분석 시작")

if analyze_button:
    if api_key.strip() == "":
        st.warning("OpenDART API Key를 입력해야 합니다.")
        st.stop()

    if company_name.strip() == "":
        st.warning("기업명을 입력해야 합니다.")
        st.stop()

    with st.spinner("기업 고유번호 목록을 불러오는 중입니다..."):
        corp_result = load_corp_codes(api_key)

    if corp_result.get("error"):
        st.warning(corp_result["message"])
        st.info("OpenDART API Key가 올바른지 확인해 주세요.")
        st.stop()

    corp_df = corp_result["data"]

    with st.spinner(f"{company_name} 재무제표를 분석하는 중입니다..."):
        main_result = analyze_company(api_key, corp_df, company_name)

    if main_result.get("error"):
        st.warning(main_result["message"])
        st.info("기업명은 DART에 등록된 상장기업명과 정확히 일치해야 합니다.")
        st.stop()

    st.session_state.main_result = main_result
    st.session_state.corp_df = corp_df
    st.session_state.api_key = api_key

    if "compare_result" in st.session_state:
        del st.session_state.compare_result

    st.success(
        f"{main_result['corp_name']} 분석이 완료되었습니다. 아래 탭에서 자유롭게 이동할 수 있습니다."
    )

if st.session_state.main_result is None:
    st.write("왼쪽 사이드바에 API Key와 기업명을 정확히 입력한 뒤 **분석 시작** 버튼을 누르세요.")
    st.write("예: 삼성전자, SK하이닉스, LG전자")
    st.write("우리가 흔히 사용하는 기업명과 DART에 등록된 정식 기업명이 다를 수 있습니다. 예: 현대차 → 현대자동차")
    st.stop()

main_result = st.session_state.main_result
corp_df = st.session_state.corp_df
api_key = st.session_state.api_key

st.subheader(
    f"선택 기업: {main_result['corp_name']} ({main_result['stock_code']})"
)

tab1, tab2, tab3 = st.tabs(
    ["재무지표 보기", "지표 분석 보기", "다른 기업과 비교하기"]
)

with tab1:
    show_financial_metrics(main_result)

with tab2:
    show_score_analysis(main_result)

with tab3:
    show_company_comparison(api_key, corp_df, main_result)

with st.expander("DART 원본 데이터 확인"):
    st.dataframe(main_result["raw_df"], use_container_width=True)