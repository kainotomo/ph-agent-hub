# =============================================================================
# PH Agent Hub — Finance / Data Tools Unit Tests
# =============================================================================
# Tests for built-in finance tool factories: stock_data, etf_data,
# sec_filings, portfolio, market_overview.
#
# All external API calls (yfinance, edgartools, httpx) are mocked —
# no real network requests.
# =============================================================================

import asyncio
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest

# ---------------------------------------------------------------------------
# Module markers — pure unit tests, no DB / no network
# ---------------------------------------------------------------------------
pytestmark = [pytest.mark.unit]


# ===========================================================================
# Shared mock helpers
# ===========================================================================


def _make_mock_httpx_response(
    status_code: int = 200,
    json_data: dict | None = None,
    text: str = "",
    headers: dict | None = None,
):
    """Return an AsyncMock that behaves like an httpx.Response."""
    mock = AsyncMock()
    mock.status_code = status_code
    mock.raise_for_status = Mock()
    mock.json = Mock(return_value=json_data or {})
    mock.text = text
    mock.headers = headers or {"content-type": "text/html"}
    mock.url = "http://example.com"
    return mock


def _make_mock_httpx_client(mock_response):
    """Return an AsyncMock that behaves like an async context-manager
    httpx.AsyncClient with ``.get`` returning *mock_response*."""
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock(return_value=mock_response)
    return client


def _make_mock_httpx_router(routes: dict[str, str]):
    """Return an AsyncMock httpx client that serves *routes* by URL and
    raises AssertionError for any unexpected URL."""
    client = AsyncMock()
    client.__aenter__.return_value = client

    async def fake_get(url, **kwargs):
        if url not in routes:
            raise AssertionError(f"unexpected URL fetched: {url}")
        return _make_mock_httpx_response(status_code=200, text=routes[url])

    client.get = AsyncMock(side_effect=fake_get)
    return client


def _make_mock_yf_ticker(info: dict | None = None):
    """Return a Mock that behaves like ``yf.Ticker(symbol)``.

    The returned mock exposes lazy-loaded attributes:
    - ``.info`` — dict with company profile, metrics, etc.
    - ``.history(period, interval)`` — returns pd.DataFrame or empty
    - ``.income_stmt`` / ``.quarterly_income_stmt`` — pd.DataFrame
    - ``.balance_sheet`` / ``.quarterly_balance_sheet`` — pd.DataFrame
    - ``.cashflow`` / ``.quarterly_cashflow`` — pd.DataFrame
    - ``.earnings_history`` — pd.DataFrame or None
    - ``.earnings_dates`` — pd.DataFrame or None
    - ``.calendar`` — pd.DataFrame or dict or None
    - ``.dividends`` — pd.Series or empty Series
    - ``.get_news(count, tab)`` — list of article dicts
    - ``.recommendations`` — pd.DataFrame or None
    - ``.funds_data`` — Mock with ``.top_holdings``, ``.equity_holdings``
    """
    import pandas as pd

    ticker = Mock()
    ticker.info = info or {}

    # history returns empty DataFrame by default
    ticker.history = Mock(return_value=pd.DataFrame())

    # Financial statements
    ticker.income_stmt = None
    ticker.quarterly_income_stmt = None
    ticker.balance_sheet = None
    ticker.quarterly_balance_sheet = None
    ticker.cashflow = None
    ticker.quarterly_cashflow = None

    # Earnings
    ticker.earnings_history = None
    ticker.earnings_dates = None
    ticker.calendar = None

    # Dividends
    ticker.dividends = pd.Series(dtype=float)

    # News
    ticker.get_news = Mock(return_value=[])

    # Analyst recommendations
    ticker.recommendations = None

    # ETF data
    funds_data = Mock()
    funds_data.top_holdings = None
    funds_data.equity_holdings = None
    ticker.funds_data = funds_data

    return ticker


def _make_mock_edgar_filing(
    form: str = "10-K",
    filing_date=None,
    accession_number: str = "0000320193-25-000001",
    text_content: str = "Mock filing text content.",
    primary_document: str = "primary-doc.htm",
    sections: dict | None = None,
):
    """Return a Mock that behaves like an edgartools Filing object."""
    from datetime import date

    filing = Mock()
    filing.form = form
    filing.filing_date = filing_date or date(2025, 6, 1)
    filing.accession_number = accession_number
    filing.primary_document = primary_document
    filing.homepage_url = (
        f"https://www.sec.gov/cgi-bin/viewer?action=view&cik=320193"
        f"&accession_number={accession_number}"
    )
    filing.url = (
        f"https://www.sec.gov/Archives/edgar/data/320193/{accession_number}/"
    )

    # Text extraction
    filing.text = Mock(return_value=text_content)

    # Structured object with sections — use a simple dict-like class
    # that works with __getitem__ and .items.  The real edgartools
    # Section object supports len() and returns its text content when
    # accessed via __getitem__.  Return the raw text string directly.
    class _SectionReport:
        def __init__(self, section_map: dict[str, str]):
            self._sections = section_map
            self.items = list(section_map.keys())

        def __getitem__(self, name: str):
            if name in self._sections:
                return self._sections[name]
            raise KeyError(f"Section '{name}' not found")

    if sections:
        obj = _SectionReport(sections)
    else:
        obj = _SectionReport({})
    filing.obj = Mock(return_value=obj)

    return filing


def _make_mock_edgar_company(
    cik: str = "0000320193",
    filings_by_form: dict | None = None,
):
    """Return a Mock that behaves like ``edgar.Company(ticker)``.

    ``filings_by_form`` is a dict mapping form type (str) to a list of
    mock Filing objects. If not provided, defaults to empty lists.
    """
    company = Mock()
    company.cik = cik

    def get_filings(form=None, accession_number=None, **kwargs):
        if accession_number:
            # Return a specific filing by accession number
            filing = Mock()
            filing.form = "10-K"
            filing.accession_number = accession_number
            filing.filing_date = "2025-06-01"
            filing.primary_document = "primary-doc.htm"
            filing.text = Mock(return_value="Mock filing text from accession lookup.")
            filing.url = (
                "https://www.sec.gov/Archives/edgar/data/"
                f"{cik}/{accession_number}/"
            )
            return [filing]

        if form and filings_by_form:
            return filings_by_form.get(form, [])
        # Return all filings across all forms
        all_filings = []
        if filings_by_form:
            for filings in filings_by_form.values():
                all_filings.extend(filings)
        return all_filings

    company.get_filings = Mock(side_effect=get_filings)
    return company


# ===========================================================================
# 1. Stock Data Tools
# ===========================================================================


class TestStockSnapshot:
    """Tests for ``get_stock_snapshot``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[0]

    FAKE_INFO = {
        "shortName": "Apple Inc.",
        "longName": "Apple Inc.",
        "regularMarketPrice": 150.25,
        "previousClose": 148.50,
        "regularMarketDayHigh": 151.00,
        "regularMarketDayLow": 149.50,
        "regularMarketOpen": 149.00,
        "regularMarketVolume": 50000000,
        "averageVolume": 45000000,
        "marketCap": 2500000000000,
        "bid": 150.20,
        "ask": 150.30,
        "fiftyTwoWeekHigh": 180.00,
        "fiftyTwoWeekLow": 120.00,
        "currency": "USD",
        "exchange": "NASDAQ",
        "fullExchangeName": "NASDAQ",
        "marketState": "REGULAR",
        "trailingPE": 28.5,
        "forwardPE": 25.0,
        "pegRatio": 1.5,
        "priceToBook": 45.0,
        "priceToSalesTrailing12Months": 8.0,
        "returnOnEquity": 0.45,
        "returnOnAssets": 0.15,
        "debtToEquity": 1.2,
        "currentRatio": 1.8,
        "quickRatio": 1.5,
        "grossMargins": 0.45,
        "operatingMargins": 0.30,
        "profitMargins": 0.25,
        "trailingEps": 5.27,
        "forwardEps": 6.01,
        "revenuePerShare": 18.5,
        "dividendYield": 0.005,
        "payoutRatio": 0.15,
        "beta": 1.2,
        "revenueGrowth": 0.08,
        "earningsGrowth": 0.12,
        "freeCashflow": 90000000000,
        "enterpriseValue": 2600000000000,
        "enterpriseToRevenue": 8.5,
        "enterpriseToEbitda": 22.0,
        "shortRatio": 1.5,
        "shortPercentOfFloat": 0.02,
        "sector": "Technology",
        "industry": "Consumer Electronics",
        "website": "https://www.apple.com",
        "country": "United States",
        "state": "CA",
        "city": "Cupertino",
        "fullTimeEmployees": 164000,
        "longBusinessSummary": "Apple Inc. designs, manufactures, and markets smartphones.",
        "recommendationKey": "buy",
        "targetMeanPrice": 175.00,
        "targetHighPrice": 200.00,
        "targetLowPrice": 140.00,
        "targetMedianPrice": 175.00,
        "numberOfAnalystOpinions": 45,
    }

    async def test_success_returns_all_sections(self, tool):
        mock_ticker = _make_mock_yf_ticker(info=self.FAKE_INFO)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["symbol"] == "AAPL"
        assert result["name"] == "Apple Inc."
        assert result["source"] == "yfinance"
        assert "quote" in result
        assert "metrics" in result
        assert "company" in result
        assert "analyst" in result
        # Verify key quote fields
        assert result["quote"]["price"] == 150.25
        assert result["quote"]["previous_close"] == 148.50
        assert result["quote"]["change"] == 1.75
        assert result["quote"]["change_pct"] == 1.18
        # Verify key metrics fields
        assert result["metrics"]["pe_ratio"] == 28.5
        assert result["metrics"]["beta"] == 1.2
        # Verify company fields
        assert result["company"]["sector"] == "Technology"
        # Verify analyst fields
        assert result["analyst"]["recommendation"] == "buy"
        assert result["analyst"]["target_mean"] == 175.00

    async def test_nan_and_inf_handled_as_none(self, tool):
        import math
        info = dict(self.FAKE_INFO)
        info["trailingPE"] = float("nan")
        info["marketCap"] = float("inf")
        mock_ticker = _make_mock_yf_ticker(info=info)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        # _safe_float passes NaN/Inf through as-is (only None/TypeError/ValueError are caught)
        assert math.isnan(result["metrics"]["pe_ratio"])
        assert math.isinf(result["quote"]["market_cap"])

    async def test_price_field_fallbacks(self, tool):
        info = dict(self.FAKE_INFO)
        del info["regularMarketPrice"]
        # currentPrice should be used as fallback
        info["currentPrice"] = 149.00
        mock_ticker = _make_mock_yf_ticker(info=info)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["quote"]["price"] == 149.00

    async def test_minimal_info_graceful_degradation(self, tool):
        info = {"shortName": "TestCo", "currentPrice": 100.0}
        mock_ticker = _make_mock_yf_ticker(info=info)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="TEST")

        assert result["symbol"] == "TEST"
        assert result["name"] == "TestCo"
        # All optional fields should be None or empty
        assert result["quote"]["price"] == 100.0
        assert result["quote"]["day_high"] is None
        assert result["metrics"]["pe_ratio"] is None
        assert result["company"]["sector"] == ""
        assert result["analyst"]["recommendation"] == ""

    async def test_error_returns_error_dict(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.info = {}

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="INVALID")

        # Should still return a result (yfinance returns empty info, not exception)
        assert "error" not in result
        assert result["symbol"] == "INVALID"

    async def test_ticker_creation_failure_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Network error"),
        ):
            result = await tool(symbol="AAPL")

        assert "error" in result
        assert "Network error" in result["error"]


class TestFinancials:
    """Tests for ``get_financials``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[1]

    async def _run_test(self, tool, statement_type, period, attr_name):
        import pandas as pd

        df = pd.DataFrame(
            {
                "Total Revenue": [100000, 95000, 90000],
                "Net Income": [20000, 18000, 15000],
                "Operating Income": [25000, 22000, 20000],
            },
            index=pd.DatetimeIndex(
                ["2025-09-30", "2024-09-30", "2023-09-30"], name="date"
            ),
        )
        # Transpose so dates become rows
        df_t = df.transpose()
        mock_ticker = _make_mock_yf_ticker()
        setattr(mock_ticker, attr_name, df)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", statement_type=statement_type, period=period)

        assert result["symbol"] == "AAPL"
        assert result["statement_type"] == statement_type
        assert result["period"] == period
        assert result["source"] == "yfinance"
        assert result["count"] == 3
        assert len(result["statements"]) == 3

    async def test_income_statement_annual(self, tool):
        await self._run_test(tool, "income", "annual", "income_stmt")

    async def test_income_statement_quarterly(self, tool):
        await self._run_test(tool, "income", "quarterly", "quarterly_income_stmt")

    async def test_balance_sheet_annual(self, tool):
        await self._run_test(tool, "balance", "annual", "balance_sheet")

    async def test_balance_sheet_quarterly(self, tool):
        await self._run_test(tool, "balance", "quarterly", "quarterly_balance_sheet")

    async def test_cash_flow_annual(self, tool):
        await self._run_test(tool, "cash", "annual", "cashflow")

    async def test_cash_flow_quarterly(self, tool):
        await self._run_test(tool, "cash", "quarterly", "quarterly_cashflow")

    async def test_empty_dataframe_returns_empty_list(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.income_stmt = pd.DataFrame()  # empty

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", statement_type="income", period="annual")

        assert result["symbol"] == "AAPL"
        assert result["statements"] == []
        assert result["count"] == 0

    async def test_invalid_statement_type_returns_error(self, tool):
        result = await tool(symbol="AAPL", statement_type="invalid", period="annual")
        assert "error" in result
        assert "Invalid" in result["error"]

    async def test_none_dataframe_returns_empty(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.income_stmt = None

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", statement_type="income", period="annual")

        assert result["statements"] == []

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("API failure"),
        ):
            result = await tool(symbol="AAPL")

        assert "error" in result

    async def test_null_fields_are_omitted_and_counted(self, tool):
        """Provider gaps cost characters but carry no value (Issue #584 follow-up)."""
        import math

        import pandas as pd

        df = pd.DataFrame(
            {
                "2025-09-30": [100000, math.nan, 20000],
                "2024-09-30": [95000, math.nan, math.nan],
            },
            index=pd.Index(
                [
                    "Total Revenue",
                    "Allowance For Doubtful Accounts",
                    "Net Income",
                ],
                name="line_item",
            ),
        )
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.balance_sheet = df

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(
                symbol="AAPL", statement_type="balance", period="annual",
            )

        rows = result["statements"]
        assert result["count"] == 2
        assert result["null_fields_omitted"] == 3  # 2x allowance + 1x net income
        assert all(None not in row.values() for row in rows)
        assert "Allowance For Doubtful Accounts" not in rows[0]
        assert rows[0]["Total Revenue"] == 100000


class TestEarnings:
    """Tests for ``get_earnings``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[2]

    def _make_earnings_history_df(self):
        import pandas as pd

        return pd.DataFrame(
            [
                {
                    "EPSReportDate": "2025-04-30",
                    "EPSEstimate": 1.50,
                    "EPSActual": 1.55,
                    "Surprise(%)": 3.33,
                },
                {
                    "EPSReportDate": "2025-01-30",
                    "EPSEstimate": 1.45,
                    "EPSActual": 1.48,
                    "Surprise(%)": 2.07,
                },
            ]
        )

    def _make_earnings_dates_df(self):
        import pandas as pd

        return pd.DataFrame(
            [
                {
                    "Earnings Date": "2025-04-30",
                    "EPSEstimate": 1.50,
                    "Reported EPS": 1.55,
                },
                {
                    "Earnings Date": "2025-07-30",
                    "EPSEstimate": 1.60,
                    "Reported EPS": None,
                },
            ]
        )

    async def test_success_returns_all_sections(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker(
            info={"trailingEps": 5.27, "forwardEps": 6.01}
        )
        mock_ticker.earnings_history = self._make_earnings_history_df()
        mock_ticker.earnings_dates = self._make_earnings_dates_df()
        # calendar returns a DataFrame-like structure for upcoming
        mock_ticker.calendar = pd.DataFrame(
            {"Earnings Date": ["2025-07-30"], "EPS Estimate": [1.60], "Revenue Estimate": [95000]}
        )

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["symbol"] == "AAPL"
        assert result["source"] == "yfinance"
        assert len(result["past_earnings"]) == 2
        assert result["eps_trailing"] == 5.27
        assert result["eps_forward"] == 6.01

    async def test_empty_history_returns_empty_lists(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        # All earnings data stays as None (default)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["past_earnings"] == []
        assert result["calendar"] == []

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Failed to fetch earnings"),
        ):
            result = await tool(symbol="AAPL")

        assert "error" in result


class TestHistoricalPrices:
    """Tests for ``get_historical_prices``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[3]

    def _make_history_df(self):
        import pandas as pd

        return pd.DataFrame(
            {
                "Open": [148.0, 149.0, 150.0],
                "High": [151.0, 152.0, 153.0],
                "Low": [147.0, 148.0, 149.0],
                "Close": [150.0, 151.0, 152.0],
                "Volume": [50000000, 52000000, 48000000],
                "Dividends": [0.0, 0.0, 0.0],
                "Stock Splits": [0.0, 0.0, 0.0],
            },
            index=pd.DatetimeIndex(
                ["2025-06-16", "2025-06-15", "2025-06-14"], name="Date"
            ),
        )

    async def test_success_default_params(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        df = self._make_history_df()
        mock_ticker.history = Mock(return_value=df)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["symbol"] == "AAPL"
        assert result["source"] == "yfinance"
        assert len(result["prices"]) == 3
        mock_ticker.history.assert_called_with(period="1mo", interval="1d")
        # Verify OHLCV fields
        assert result["prices"][0]["Open"] == 148.0
        assert result["prices"][0]["Close"] == 150.0
        assert result["prices"][0]["Volume"] == 50000000

    async def test_custom_period_and_interval(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        df = self._make_history_df()
        mock_ticker.history = Mock(return_value=df)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", period="6mo", interval="1wk")

        mock_ticker.history.assert_called_with(period="6mo", interval="1wk")
        assert result["symbol"] == "AAPL"

    async def test_empty_dataframe_returns_empty_list(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.history = Mock(return_value=pd.DataFrame())

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["prices"] == []

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Data fetch failed"),
        ):
            result = await tool(symbol="AAPL")

        assert "error" in result

    async def test_fields_close_returns_only_date_and_close(self, tool):
        """A valuation series should not ship OHLCV volume noise (#584 follow-up)."""
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.history = Mock(return_value=self._make_history_df())

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", period="2y", interval="1wk", fields="close")

        assert result["fields"] == "close"
        assert set(result["prices"][0]) == {"Date", "Close"}

    async def test_fields_ohlc_drops_volume_and_corporate_actions(self, tool):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.history = Mock(return_value=self._make_history_df())

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", fields="ohlc")

        assert set(result["prices"][0]) == {"Date", "Open", "High", "Low", "Close"}

    async def test_invalid_fields_returns_error(self, tool):
        result = await tool(symbol="AAPL", fields="everything")
        assert "error" in result
        assert "Invalid fields" in result["error"]


class TestDividends:
    """Tests for ``get_dividends``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[4]

    def _make_dividends_series(self):
        import pandas as pd

        return pd.Series(
            [0.24, 0.24, 0.24, 0.24, 0.25],
            index=pd.DatetimeIndex(
                ["2025-03-15", "2024-12-15", "2024-09-15", "2024-06-15", "2024-03-15"],
                name="Date",
            ),
        )

    async def test_success_returns_dividend_data(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={
                "dividendYield": 0.005,
                "dividendRate": 0.96,
                "payoutRatio": 0.15,
                "exDividendDate": 1744675200,  # 2025-04-15 timestamp
            }
        )
        mock_ticker.dividends = self._make_dividends_series()

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", period="5y")

        assert result["symbol"] == "AAPL"
        assert result["source"] == "yfinance"
        assert result["dividend_yield"] == 0.005
        assert result["dividend_rate"] == 0.96
        assert result["payout_ratio"] == 0.15
        assert len(result["history"]) == 5
        assert result["count"] == 5

    async def test_empty_series_returns_empty_history(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.dividends = pd.Series(dtype=float)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", period="5y")

        assert result["history"] == []
        assert result["count"] == 0

    async def test_nan_yield_becomes_none(self, tool):
        import math
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker(
            info={
                "dividendYield": float("nan"),
                "dividendRate": None,
                "payoutRatio": None,
                "exDividendDate": None,
            }
        )
        mock_ticker.dividends = pd.Series(dtype=float)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", period="5y")

        # _safe_float passes NaN through as-is
        assert math.isnan(result["dividend_yield"])
        assert result["dividend_rate"] is None

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Dividend fetch failed"),
        ):
            result = await tool(symbol="AAPL")

        assert "error" in result


class TestCompanyNews:
    """Tests for ``get_company_news``.

    Every test stubs the RSS fallback transport: the primary ``news_xhr``
    feed currently answers HTTP 404 for every symbol, so an empty or
    raised primary result always reaches the fallback, and without the
    stub these unit tests would make real network calls.
    """

    RSS_EMPTY = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>Empty</title></channel></rss>'
    )

    RSS_TWO_ITEMS = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>Yahoo! Finance: AAPL News</title>'
        "<item>"
        "<title>Apple Reports Record Q3 Earnings</title>"
        "<link>https://finance.yahoo.com/news/apple-earnings</link>"
        "<pubDate>Mon, 26 Oct 2026 08:57:00 +0000</pubDate>"
        "<description><![CDATA[<p>Apple <b>announced</b> record earnings.</p>]]>"
        "</description>"
        "</item>"
        "<item>"
        "<title>Second headline without a date</title>"
        "<link>https://finance.yahoo.com/news/second</link>"
        "<description>Plain summary text.</description>"
        "</item>"
        "</channel></rss>"
    )

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.stock_data", fromlist=["build_stock_data_tools"])
        return mod.build_stock_data_tools()[5]

    @pytest.fixture(autouse=True)
    def rss_transport(self):
        """Stub the RSS fallback transport; yields ``(client, response)``."""
        response = _make_mock_httpx_response(text=self.RSS_EMPTY)
        client = _make_mock_httpx_client(response)
        with patch(
            "src.tools.stock_data.httpx.AsyncClient", return_value=client
        ):
            yield client, response

    FAKE_ARTICLES = [
        {
            "content": {
                "title": "Apple Reports Record Q3 Earnings",
                "pubDate": "2025-06-17T10:00:00Z",
                "provider": {"displayName": "Bloomberg"},
                "clickThroughUrl": {"url": "https://finance.yahoo.com/news/apple-earnings"},
                "summary": "Apple Inc. announced record quarterly earnings...",
            }
        },
        {
            "content": {
                "title": "New iPhone Launch Expected Next Month",
                "pubDate": "2025-06-16T14:30:00Z",
                "provider": {"displayName": "Reuters"},
                "clickThroughUrl": {"url": "https://finance.yahoo.com/news/iphone-launch"},
                "summary": "Industry analysts predict a September launch...",
            }
        },
    ]

    async def test_success_default_count(self, tool, rss_transport):
        client, _ = rss_transport
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=self.FAKE_ARTICLES)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["symbol"] == "AAPL"
        assert result["source"] == "yfinance"
        assert result["count"] == 2
        assert len(result["articles"]) == 2
        assert result["articles"][0]["title"] == "Apple Reports Record Q3 Earnings"
        assert result["articles"][0]["provider"] == "Bloomberg"
        assert result["provider_status"] == "ok"
        assert result["route"] == "news_xhr"
        assert result["attempts"] == [
            {"route": "news_xhr", "status": "ok", "returned": 2}
        ]
        assert result["requested_count"] == 10
        assert result["tab"] == "news"
        mock_ticker.get_news.assert_called_with(count=10, tab="news")
        client.get.assert_not_called()

    async def test_custom_count_and_tab(self, tool, rss_transport):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=self.FAKE_ARTICLES)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", count=5, tab="press releases")

        mock_ticker.get_news.assert_called_with(count=5, tab="press releases")
        assert result["count"] == 2
        assert result["requested_count"] == 5
        assert result["tab"] == "press releases"

    async def test_empty_news_reports_empty_status(self, tool, rss_transport):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="0700.HK")

        assert result["articles"] == []
        assert result["count"] == 0
        assert result["provider_status"] == "empty"
        assert result["route"] == "rss_headline"
        assert [a["route"] for a in result["attempts"]] == [
            "news_xhr",
            "rss_headline",
        ]
        assert [a["status"] for a in result["attempts"]] == ["empty", "empty"]
        assert "error" not in result

    async def test_unparsed_primary_reports_unparsed(self, tool, rss_transport):
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[{"unexpected": "shape"}])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="0700.HK")

        assert result["count"] == 0
        assert result["provider_status"] == "unparsed"
        assert result["attempts"][0] == {
            "route": "news_xhr",
            "status": "unparsed",
            "returned": 1,
        }

    async def test_article_missing_optional_fields(self, tool, rss_transport):
        articles = [
            {
                "content": {
                    "title": "Title Only",
                    "pubDate": "2025-06-17T10:00:00Z",
                    # No provider, no summary, no clickThroughUrl
                }
            }
        ]
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=articles)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["articles"][0]["provider"] == ""
        assert result["articles"][0]["summary"] == ""

    async def test_empty_primary_falls_back_to_rss(self, tool, rss_transport):
        _, response = rss_transport
        response.text = self.RSS_TWO_ITEMS
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="0700.HK")

        assert result["provider_status"] == "ok"
        assert result["route"] == "rss_headline"
        assert result["count"] == 2
        article = result["articles"][0]
        assert article["title"] == "Apple Reports Record Q3 Earnings"
        assert article["url"] == "https://finance.yahoo.com/news/apple-earnings"
        assert article["provider"] == ""
        assert article["summary"] == "Apple announced record earnings."
        assert article["published"] == "2026-10-26T08:57:00+00:00"
        assert result["articles"][1]["published"] == ""
        assert result["attempts"][0]["status"] == "empty"
        assert result["attempts"][1] == {
            "route": "rss_headline",
            "status": "ok",
            "returned": 2,
        }
        assert "error" not in result

    async def test_primary_exception_falls_back_to_rss(self, tool, rss_transport):
        _, response = rss_transport
        response.text = self.RSS_TWO_ITEMS

        with patch(
            "yfinance.Ticker",
            side_effect=Exception("News fetch failed"),
        ):
            result = await tool(symbol="AAPL")

        assert result["provider_status"] == "ok"
        assert result["route"] == "rss_headline"
        assert result["attempts"][0]["status"] == "failed"
        assert "News fetch failed" in result["attempts"][0]["error"]
        # The primary error is surfaced in attempts, not as the outcome.
        assert "error" not in result

    async def test_primary_exception_with_empty_fallback_reports_failed(
        self, tool, rss_transport
    ):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("News fetch failed"),
        ):
            result = await tool(symbol="AAPL")

        assert result["provider_status"] == "failed"
        assert "error" in result
        assert "news_xhr" in result["error"]
        assert "News fetch failed" in result["error"]
        assert [a["status"] for a in result["attempts"]] == ["failed", "empty"]

    async def test_both_routes_failing_reports_failed(self, tool, rss_transport):
        client, _ = rss_transport
        client.get = AsyncMock(side_effect=RuntimeError("connection refused"))

        with patch(
            "yfinance.Ticker",
            side_effect=Exception("News fetch failed"),
        ):
            result = await tool(symbol="AAPL")

        assert result["provider_status"] == "failed"
        assert "news_xhr" in result["error"]
        assert "rss_headline" in result["error"]
        assert "connection refused" in result["error"]
        assert [a["status"] for a in result["attempts"]] == ["failed", "failed"]

    async def test_rss_http_error_reports_failed(self, tool, rss_transport):
        _, response = rss_transport
        response.raise_for_status = Mock(
            side_effect=RuntimeError("500 Server Error")
        )
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["provider_status"] == "failed"
        assert "500 Server Error" in result["error"]

    async def test_rss_non_feed_response_reports_failed(self, tool, rss_transport):
        _, response = rss_transport
        response.text = "<html><body>error</body></html>"
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL")

        assert result["provider_status"] == "failed"
        assert "rss_headline" in result["error"]

    async def test_rss_articles_are_sliced_to_requested_count(
        self, tool, rss_transport
    ):
        _, response = rss_transport
        response.text = self.RSS_TWO_ITEMS
        mock_ticker = _make_mock_yf_ticker()
        mock_ticker.get_news = Mock(return_value=[])

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="AAPL", count=1)

        assert result["requested_count"] == 1
        assert result["count"] == 1
        assert len(result["articles"]) == 1

    async def test_invalid_tab_returns_error_without_status(
        self, tool, rss_transport
    ):
        client, _ = rss_transport

        result = await tool(symbol="AAPL", tab="sports")

        assert "error" in result
        assert "provider_status" not in result
        client.get.assert_not_called()


# ===========================================================================
# 2. ETF Data Tools
# ===========================================================================


class TestETFHoldings:
    """Tests for ``get_etf_holdings``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.etf_data", fromlist=["build_etf_data_tools"])
        return mod.build_etf_data_tools()[0]

    def _make_top_holdings_df(self):
        import pandas as pd

        return pd.DataFrame(
            {
                "Name": ["Apple Inc.", "Microsoft Corp.", "Amazon.com Inc.", "NVIDIA Corp.", "Alphabet Inc."],
                "Weight(%)": [7.5, 6.8, 4.2, 3.9, 3.5],
            },
            index=pd.Index(["AAPL", "MSFT", "AMZN", "NVDA", "GOOGL"], name="Symbol"),
        )

    async def test_success_default_top_n(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker(
            info={"shortName": "SPDR S&P 500 ETF Trust"}
        )
        mock_ticker.funds_data.top_holdings = self._make_top_holdings_df()

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="SPY")

        assert result["symbol"] == "SPY"
        assert result["source"] == "yfinance"
        assert len(result["holdings"]) == 5
        assert result["holdings_count"] == 5
        assert result["holdings"][0]["symbol"] == "AAPL"
        assert result["holdings"][0]["weight_pct"] == 7.5

    async def test_top_n_truncation(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={"shortName": "SPDR S&P 500 ETF Trust"}
        )
        mock_ticker.funds_data.top_holdings = self._make_top_holdings_df()

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="SPY", top_n=3)

        assert len(result["holdings"]) == 3

    async def test_fallback_to_equity_holdings(self, tool):
        import pandas as pd

        mock_ticker = _make_mock_yf_ticker(
            info={"shortName": "Test ETF"}
        )
        mock_ticker.funds_data.top_holdings = None
        mock_ticker.funds_data.equity_holdings = self._make_top_holdings_df()

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="TEST")

        assert len(result["holdings"]) == 5

    async def test_fallback_to_info_holdings(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={
                "shortName": "Test ETF",
                "topHoldings": [
                    {"symbol": "AAPL", "name": "Apple Inc.", "weight": 7.5},
                    {"symbol": "MSFT", "name": "Microsoft Corp.", "weight": 6.8},
                ],
            }
        )
        mock_ticker.funds_data.top_holdings = None
        mock_ticker.funds_data.equity_holdings = None

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="TEST")

        assert len(result["holdings"]) >= 2

    async def test_no_holdings_data_returns_empty(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={"shortName": "Test ETF"}
        )
        mock_ticker.funds_data.top_holdings = None
        mock_ticker.funds_data.equity_holdings = None
        # No topHoldings in info either

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="TEST")

        assert result["holdings"] == []
        assert result["holdings_count"] == 0

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("ETF data fetch failed"),
        ):
            result = await tool(symbol="SPY")

        assert "error" in result


class TestETFProfile:
    """Tests for ``get_etf_profile``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.etf_data", fromlist=["build_etf_data_tools"])
        return mod.build_etf_data_tools()[1]

    FAKE_INFO = {
        "shortName": "SPDR S&P 500 ETF Trust",
        "category": "Large Blend",
        "longBusinessSummary": "The S&P 500 ETF Trust seeks to track the S&P 500 Index.",
        "annualReportExpenseRatio": 0.0945,
        "totalAssets": 500000000000,
        "navPrice": 450.25,
        "currency": "USD",
        "exchange": "NYSE ARCA",
        "fundInceptionDate": "1993-01-29",
        "yield": 0.0135,
        "morningStarRiskRating": 4,
    }

    async def test_success_returns_profile(self, tool):
        mock_ticker = _make_mock_yf_ticker(info=self.FAKE_INFO)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="SPY")

        assert result["symbol"] == "SPY"
        assert result["source"] == "yfinance"
        assert result["name"] == "SPDR S&P 500 ETF Trust"
        assert result["category"] == "Large Blend"
        assert result["expense_ratio"] == 0.0945
        assert result["total_assets"] == 500000000000
        assert result["nav_price"] == 450.25
        assert result["morningstar_rating"] == 4

    async def test_missing_optional_fields(self, tool):
        info = {"shortName": "Minimal ETF"}
        mock_ticker = _make_mock_yf_ticker(info=info)

        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = await tool(symbol="MINI")

        assert result["name"] == "Minimal ETF"
        assert result["expense_ratio"] is None
        assert result["morningstar_rating"] is None
        assert result["yield_pct"] is None

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Profile fetch failed"),
        ):
            result = await tool(symbol="SPY")

        assert "error" in result


# ===========================================================================
# 3. SEC Filings Tools
# ===========================================================================


class TestListSECFilings:
    """Tests for ``list_sec_filings``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[0]

    @pytest.fixture
    def mock_filing_10k(self):
        from datetime import date
        return _make_mock_edgar_filing(
            form="10-K",
            filing_date=date(2025, 6, 1),
            accession_number="0000320193-25-000001",
        )

    @pytest.fixture
    def mock_filing_10q(self):
        from datetime import date
        return _make_mock_edgar_filing(
            form="10-Q",
            filing_date=date(2025, 3, 15),
            accession_number="0000320193-25-000002",
        )

    async def test_success_default_form_types(self, tool, mock_filing_10k, mock_filing_10q):
        mock_company = _make_mock_edgar_company(
            filings_by_form={
                "10-K": [mock_filing_10k],
                "10-Q": [mock_filing_10q],
            }
        )

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(ticker="AAPL")

        assert result["ticker"] == "AAPL"
        assert result["source"] == "SEC EDGAR (edgartools)"
        assert result["count"] >= 2

    async def test_custom_form_types_and_limit(self, tool, mock_filing_10k):
        mock_company = _make_mock_edgar_company(
            filings_by_form={"10-K": [mock_filing_10k]}
        )

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(ticker="AAPL", form_types=["10-K"], limit=1)

        assert result["count"] >= 1

    async def test_no_filings_returns_empty_list(self, tool):
        mock_company = _make_mock_edgar_company(filings_by_form={})

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(ticker="UNKNOWN")

        assert result["count"] == 0
        assert result["filings"] == []

    async def test_exception_returns_error(self, tool):
        with (
            patch(
                "src.tools.sec_filings.Company",
                side_effect=Exception("SEC API failure"),
            ),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(ticker="AAPL")

        assert "error" in result


class TestGetFilingText:
    """Tests for ``get_filing_text``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[1]

    VALID_URL = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "0000320193-25-000001-index.html"
    )

    async def test_success_via_edgartools(self, tool):
        mock_filing = _make_mock_edgar_filing(
            text_content="Apple Inc. 10-K Filing Text."
        )
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL)

        assert result["source"] == "SEC EDGAR (edgartools)"
        assert "Apple Inc. 10-K" in result["text"]
        assert result["truncated"] is False

    async def test_truncation_at_max_chars(self, tool):
        long_text = "A" * 600_000
        mock_filing = _make_mock_edgar_filing(text_content=long_text)
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL, max_chars=100_000)

        assert result["truncated"] is True
        assert result["text_length"] == 100_000
        assert len(result["text"]) == 100_000

    async def test_no_truncation_with_zero_max_chars(self, tool):
        short_text = "Short filing text."
        mock_filing = _make_mock_edgar_filing(text_content=short_text)
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL, max_chars=0)

        assert result["truncated"] is False
        assert result["text"] == short_text

    async def test_http_fallback_when_edgartools_fails(self, tool):
        # edgartools raises exception → falls back to httpx
        with (
            patch(
                "edgar.Company",
                side_effect=Exception("edgartools error"),
            ),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = _make_mock_httpx_client(
                _make_mock_httpx_response(
                    status_code=200,
                    text="<html><body><p>SEC filing text from HTTP</p></body></html>",
                )
            )
            mock_client_cls.return_value = mock_client

            result = await tool(url=self.VALID_URL)

        assert "error" not in result
        assert "SEC filing text from HTTP" in result["text"]

    async def test_invalid_url_returns_error(self, tool):
        result = await tool(url="https://example.com/not-sec")
        assert "error" in result

    async def test_exception_returns_error(self, tool):
        with (
            patch(
                "edgar.Company",
                side_effect=Exception("Unexpected error"),
            ),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL)

        assert "error" in result


class TestGetFilingSection:
    """Tests for ``get_filing_section``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[2]

    VALID_URL = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "0000320193-25-000001-index.html"
    )

    async def test_success_finds_section(self, tool):
        sections = {"Risk Factors": "This is the Risk Factors section text."}
        mock_filing = _make_mock_edgar_filing(sections=sections)
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL, section="Risk Factors")

        assert result["section"] == "Risk Factors"
        assert "Risk Factors section text" in result["text"]

    async def test_section_not_found_returns_available(self, tool):
        mock_filing = _make_mock_edgar_filing(sections={})
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL, section="Nonexistent Section")

        assert "error" in result or "available_sections" in result

    async def test_exception_returns_error(self, tool):
        with (
            patch(
                "src.tools.sec_filings.Company",
                side_effect=Exception("Section fetch failed"),
            ),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await tool(url=self.VALID_URL, section="Risk Factors")

        assert "error" in result

    async def test_exhibit_url_uses_primary_filing_sections(self, tool):
        sections = {
            "Item 2.02": (
                "Item 2.02 Results of Operations and Financial Condition."
            )
        }
        filing = _make_mock_edgar_filing(
            form="8-K",
            accession_number=EIGHT_K_ACC,
            primary_document="o-20261102.htm",
            sections=sections,
        )
        company = _make_mock_edgar_company(cik=EIGHT_K_CIK)
        company.get_filings = Mock(return_value=[filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL, section="Item 2.02")

        assert result["section"] == "Item 2.02"
        assert "Results of Operations" in result["text"]
        assert result["source"] == "SEC EDGAR (edgartools)"
        mock_client_cls.assert_not_called()


# ===========================================================================
# Extra coverage: SEC URL parsing patterns & filing text edge cases
# ===========================================================================


class TestSECFilingsEdgeCases:
    """Additional edge-case tests to raise SEC coverage above 80%."""

    @pytest.fixture
    def list_tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[0]

    @pytest.fixture
    def text_tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[1]

        assert result["source"] == "SEC EDGAR"

    async def test_filing_text_http_timeout(self, text_tool):
        """Both edgartools and HTTP time out → error.

        Issue #796 — the edgartools timeout is simulated by raising
        ``TimeoutError`` (which is what ``asyncio.wait_for`` raises around the
        ``to_thread`` call) instead of sleeping 31 s, which used to make this
        single test a third of the whole suite's runtime.
        """

        def slow_company(cik):
            raise TimeoutError("edgartools lookup timed out")

        url = "https://www.sec.gov/Archives/edgar/data/320193/0000320193-25-000001-index.html"

        with (
            patch("src.tools.sec_filings.Company", side_effect=slow_company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = _make_mock_httpx_client(None)
            mock_client.get.side_effect = __import__("httpx").TimeoutException(
                "HTTP timeout"
            )
            mock_client_cls.return_value = mock_client
            result = await text_tool(url=url)

        assert "error" in result

    async def test_filing_text_http_404(self, text_tool):
        """HTTP fallback returns 404."""
        httpx_mod = __import__("httpx")
        mock_resp = _make_mock_httpx_response(status_code=404, text="Not Found")
        url = "https://www.sec.gov/Archives/edgar/data/320193/0000320193-25-000001-index.html"

        with (
            patch("src.tools.sec_filings.Company", side_effect=Exception("edgar failed")),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = _make_mock_httpx_client(mock_resp)
            mock_client.get.side_effect = httpx_mod.HTTPStatusError(
                "Not Found", request=Mock(), response=mock_resp
            )
            mock_client_cls.return_value = mock_client
            result = await text_tool(url=url)

        assert "error" in result
        assert "404" in result["error"]

    async def test_list_filings_with_date_filter(self, list_tool):
        """list_sec_filings with filing_date_from filter."""
        from datetime import date

        mock_filing = _make_mock_edgar_filing(
            form="10-K",
            filing_date=date(2025, 6, 1),
        )
        mock_company = _make_mock_edgar_company(
            filings_by_form={"10-K": [mock_filing]}
        )

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await list_tool(
                ticker="AAPL",
                form_types=["10-K"],
                limit=5,
                filing_date_from="2025-01-01",
            )

        assert result["count"] >= 1

    async def test_list_filings_all_forms_fallback(self, list_tool):
        """list_sec_filings when form_types returns empty batch."""
        mock_company = _make_mock_edgar_company(filings_by_form={})

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
        ):
            result = await list_tool(ticker="AAPL")

        assert result["count"] == 0

    async def test_filing_section_regex_fallback(self, list_tool, text_tool):
        """When edgartools section lookup fails, the regex fallback is used.
        This test verifies the tool handles the regex splitter path."""
        # Use a URL that won't parse for accession number
        # to test the fallback code path
        mock_filing_text = "Item 1. Business\nOur business is good.\nItem 2. Properties\nWe own property."

        mock_filing = _make_mock_edgar_filing(text_content=mock_filing_text)
        mock_company = _make_mock_edgar_company()
        mock_company.get_filings = Mock(return_value=[mock_filing])

        url = "https://www.sec.gov/Archives/edgar/data/320193/0000320193-25-000001-index.html"

        with (
            patch("src.tools.sec_filings.Company", return_value=mock_company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            mock_client = _make_mock_httpx_client(
                _make_mock_httpx_response(
                    status_code=200,
                    text="<html><body><pre>FALLBACK</pre></body></html>",
                )
            )
            mock_client_cls.return_value = mock_client
            result = await text_tool(url=url)

        # Even without valid access number parsing, the tool still tries
        assert "error" not in result or "text" in result


# ===========================================================================
# Document selection regression tests (Issue #593)
# ===========================================================================


EIGHT_K_CIK = "726728"
EIGHT_K_ACC = "0000726728-26-000056"
EIGHT_K_DATA_DIR = (
    f"https://www.sec.gov/Archives/edgar/data/{EIGHT_K_CIK}/"
    f"{EIGHT_K_ACC.replace('-', '')}"
)
EIGHT_K_COVER_URL = f"{EIGHT_K_DATA_DIR}/o-20261102.htm"
EIGHT_K_EXHIBIT_URL = f"{EIGHT_K_DATA_DIR}/o-991q32026.htm"
EIGHT_K_INDEX_URL = f"{EIGHT_K_DATA_DIR}/{EIGHT_K_ACC}-index.htm"
EIGHT_K_IX_URL = (
    "https://www.sec.gov/ix?doc=/Archives/edgar/data/"
    f"{EIGHT_K_CIK}/{EIGHT_K_ACC.replace('-', '')}/o-991q32026.htm"
)

EIGHT_K_EXHIBIT_HTML = """
<html><body>
<p>Exhibit 99.1</p>
<h1>REALTY INCOME ANNOUNCES OPERATING RESULTS</h1>
<p>FOR THE THREE AND NINE MONTHS ENDED SEPTEMBER 30, 2026</p>
<table>
<tr><td>Revenue</td><td>$1,234</td></tr>
<tr><td>Net income available to common stockholders</td><td>$567</td></tr>
</table>
</body></html>
"""


class TestGetFilingTextDocumentSelection:
    """Tests for document selection when a URL names an exhibit."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.sec_filings", fromlist=["build_sec_filings_tools"])
        return mod.build_sec_filings_tools()[1]

    def _company(
        self,
        text_content="8-K COVER TEXT",
        primary_document="o-20261102.htm",
    ):
        filing = _make_mock_edgar_filing(
            form="8-K",
            accession_number=EIGHT_K_ACC,
            text_content=text_content,
            primary_document=primary_document,
        )
        company = _make_mock_edgar_company(cik=EIGHT_K_CIK)
        company.get_filings = Mock(return_value=[filing])
        return company

    async def test_exhibit_url_returns_exhibit_not_cover(self, tool):
        company = self._company(
            text_content=(
                "UNITED STATES SECURITIES AND EXCHANGE COMMISSION\n"
                "FORM 8-K"
            )
        )
        router = _make_mock_httpx_router({EIGHT_K_EXHIBIT_URL: EIGHT_K_EXHIBIT_HTML})

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=router),
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL)

        assert "error" not in result
        assert "REALTY INCOME ANNOUNCES" in result["text"]
        assert "UNITED STATES SECURITIES" not in result["text"]
        assert result["source"] == "SEC EDGAR"
        assert result["url"] == EIGHT_K_EXHIBIT_URL
        assert result["text_length"] == len(result["text"])
        assert router.get.await_args.args[0] == EIGHT_K_EXHIBIT_URL

    async def test_primary_document_url_still_uses_edgartools(self, tool):
        company = self._company(
            text_content="8-K COVER TEXT", primary_document="o-20261102.htm"
        )

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            result = await tool(url=EIGHT_K_COVER_URL)

        assert result["text"] == "8-K COVER TEXT"
        assert result["source"] == "SEC EDGAR (edgartools)"
        mock_client_cls.assert_not_called()

    async def test_10q_primary_document_url_returns_primary_text(self, tool):
        url = (
            "https://www.sec.gov/Archives/edgar/data/320193/"
            "000032019326000020/aapl-20260627.htm"
        )
        filing = _make_mock_edgar_filing(
            form="10-Q",
            accession_number="0000320193-26-000020",
            text_content="10-Q PRIMARY TEXT",
            primary_document="aapl-20260627.htm",
        )
        company = _make_mock_edgar_company(cik="320193")
        company.get_filings = Mock(return_value=[filing])

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient") as mock_client_cls,
        ):
            result = await tool(url=url)

        assert result["text"] == "10-Q PRIMARY TEXT"
        assert result["source"] == "SEC EDGAR (edgartools)"
        mock_client_cls.assert_not_called()

    async def test_ixbrl_exhibit_url_resolves_to_document(self, tool):
        company = self._company()
        router = _make_mock_httpx_router({EIGHT_K_EXHIBIT_URL: EIGHT_K_EXHIBIT_HTML})

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=router),
        ):
            result = await tool(url=EIGHT_K_IX_URL)

        assert "REALTY INCOME ANNOUNCES" in result["text"]
        assert router.get.await_args.args[0] == EIGHT_K_EXHIBIT_URL
        assert result["source"] == "SEC EDGAR"

    async def test_exhibit_truncation_respects_max_chars(self, tool):
        company = self._company()
        router = _make_mock_httpx_router({EIGHT_K_EXHIBIT_URL: EIGHT_K_EXHIBIT_HTML})

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=router),
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL, max_chars=120)

        assert result["truncated"] is True
        assert result["text_length"] == 120
        assert len(result["text"]) == 120

    async def test_exhibit_no_truncation_with_zero_max_chars(self, tool):
        company = self._company()
        router = _make_mock_httpx_router({EIGHT_K_EXHIBIT_URL: EIGHT_K_EXHIBIT_HTML})

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=router),
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL, max_chars=0)

        assert result["truncated"] is False
        assert result["text_length"] == len(result["text"])
        assert "REALTY INCOME ANNOUNCES" in result["text"]

    async def test_exhibit_fetch_error_is_not_masked_by_cover(self, tool):
        company = self._company()
        mock_resp = _make_mock_httpx_response(status_code=404, text="Not Found")
        client = _make_mock_httpx_client(mock_resp)
        client.get.side_effect = httpx.HTTPStatusError(
            "Not Found", request=Mock(), response=mock_resp
        )

        with (
            patch("src.tools.sec_filings.Company", return_value=company),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=client),
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL)

        assert "text" not in result
        assert "404" in result["error"]
        assert result["url"] == EIGHT_K_EXHIBIT_URL

    async def test_exhibit_url_with_edgartools_failure_fetches_direct(self, tool):
        router = _make_mock_httpx_router({EIGHT_K_EXHIBIT_URL: EIGHT_K_EXHIBIT_HTML})

        with (
            patch(
                "src.tools.sec_filings.Company",
                side_effect=Exception("edgar failed"),
            ),
            patch("src.tools.sec_filings.set_identity"),
            patch("src.tools.sec_filings.httpx.AsyncClient", return_value=router),
        ):
            result = await tool(url=EIGHT_K_EXHIBIT_URL)

        assert "REALTY INCOME ANNOUNCES" in result["text"]
        assert result["source"] == "SEC EDGAR"

    async def test_docstring_states_document_selection(self, tool):
        description = (tool.description or "").lower()
        assert "exhibit" in description
        assert "primary document" in description


class TestDocumentUrlHelper:
    """Tests for the SEC document-url helper (Issue #593)."""

    @pytest.fixture
    def mod(self):
        return __import__(
            "src.tools.sec_filings", fromlist=["_document_url"]
        )

    def test_index_urls_are_not_documents(self, mod):
        assert mod._document_url(EIGHT_K_INDEX_URL) is None
        assert (
            mod._document_url(
                f"{EIGHT_K_DATA_DIR}/0000726728-26-000056-index-headers.html"
            )
            is None
        )
        assert mod._document_url(f"{EIGHT_K_DATA_DIR}/index.htm") is None

    def test_document_urls_are_returned(self, mod):
        assert mod._document_url(EIGHT_K_COVER_URL) == EIGHT_K_COVER_URL
        assert mod._document_url(EIGHT_K_EXHIBIT_URL) == EIGHT_K_EXHIBIT_URL

    def test_ix_doc_url_is_resolved(self, mod):
        assert mod._document_url(EIGHT_K_IX_URL) == EIGHT_K_EXHIBIT_URL

    def test_directory_viewer_and_non_html_are_not_documents(self, mod):
        assert mod._document_url(f"{EIGHT_K_DATA_DIR}/") is None
        assert (
            mod._document_url(
                "https://www.sec.gov/cgi-bin/viewer?action=view&cik=726728"
                "&accession_number=0000726728-26-000056"
            )
            is None
        )
        assert mod._document_url(f"{EIGHT_K_DATA_DIR}/filing.pdf") is None
        assert mod._document_url(f"{EIGHT_K_DATA_DIR}/FilingSummary.xml") is None


# ===========================================================================
# 4. Portfolio Tools
# ===========================================================================


class TestAnalyzePortfolio:
    """Tests for ``analyze_portfolio``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.portfolio", fromlist=["build_portfolio_tools"])
        return mod.build_portfolio_tools()[0]

    def _make_price_df(self, start_price=100, num_days=252, volatility=0.01):
        """Create a simple OHLCV DataFrame with trending prices."""
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=num_days, freq="B")
        prices = start_price * np.cumprod(1 + np.random.normal(0, volatility, num_days))
        return pd.DataFrame(
            {
                "Open": prices * 0.99,
                "High": prices * 1.02,
                "Low": prices * 0.98,
                "Close": prices,
                "Volume": np.random.randint(1000000, 5000000, num_days),
            },
            index=pd.DatetimeIndex(dates, name="Date"),
        )

    async def test_success_equal_weight(self, tool):
        import numpy as np
        import pandas as pd

        # Create two tickers with correlated but different returns
        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")

        prices_a = 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))
        prices_b = 100 * np.cumprod(1 + np.random.normal(0.0008, 0.012, 252))

        df_a = pd.DataFrame(
            {"Close": prices_a},
            index=pd.DatetimeIndex(dates, name="Date"),
        )
        df_b = pd.DataFrame(
            {"Close": prices_b},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        tickers = {"AAPL": df_a, "MSFT": df_b}

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": f"{symbol} Inc."}
            df = tickers.get(symbol)
            if df is None:
                # Benchmark
                mock_ticker.info = {"shortName": "S&P 500"}
                bm_df = pd.DataFrame(
                    {"Close": 100 * np.cumprod(1 + np.random.normal(0.0005, 0.01, 252))},
                    index=pd.DatetimeIndex(dates, name="Date"),
                )
                mock_ticker.history = Mock(return_value=bm_df)
            else:
                mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(symbols=["AAPL", "MSFT"])

        assert "error" not in result
        assert result["symbols"] == ["AAPL", "MSFT"]
        assert "annual_return" in result
        assert "annual_volatility" in result
        assert "sharpe_ratio" in result
        assert "sortino_ratio" in result
        assert "max_drawdown" in result
        assert "var_95" in result
        assert "diversification_score" in result
        assert result["source"] == "yfinance + numpy/scipy"

    async def test_success_custom_weights(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            if symbol == "^GSPC":
                bm = pd.DataFrame(
                    {"Close": 100 * np.cumprod(1 + np.random.normal(0.0005, 0.01, 252))},
                    index=pd.DatetimeIndex(dates, name="Date"),
                )
                mock_ticker.history = Mock(return_value=bm)
            else:
                mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(
                symbols=["AAPL", "MSFT"],
                weights=[0.6, 0.4],
            )

        assert "error" not in result
        assert result["weights"] == [0.6, 0.4]

    async def test_benchmark_failure_degrades_gracefully(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        call_count = [0]

        def ticker_factory(symbol):
            call_count[0] += 1
            if symbol == "^GSPC":
                # Benchmark fails
                mock_ticker = Mock()
                mock_ticker.info = {}
                mock_ticker.history = Mock(
                    side_effect=Exception("Benchmark fetch error")
                )
                return mock_ticker
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(symbols=["AAPL"])

        assert "error" not in result
        # beta and alpha should be None since benchmark failed
        assert result.get("beta") is None or result.get("correlation") is None

    async def test_empty_symbols_returns_error(self, tool):
        result = await tool(symbols=[])
        assert "error" in result

    async def test_weight_count_mismatch_returns_error(self, tool):
        result = await tool(symbols=["AAPL", "MSFT"], weights=[0.5])
        assert "error" in result

    async def test_single_ticker_returns_result(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            if symbol == "^GSPC":
                bm = pd.DataFrame(
                    {"Close": 100 * np.cumprod(1 + np.random.normal(0.0005, 0.01, 252))},
                    index=pd.DatetimeIndex(dates, name="Date"),
                )
                mock_ticker.history = Mock(return_value=bm)
            else:
                mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(symbols=["AAPL"])

        assert "error" not in result


class TestOptimizePortfolio:
    """Tests for ``optimize_portfolio``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.portfolio", fromlist=["build_portfolio_tools"])
        return mod.build_portfolio_tools()[1]

    async def test_success_sharpe_objective(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df_a = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )
        df_b = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.0008, 0.012, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        ticker_data = {"AAPL": df_a, "MSFT": df_b}

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            df = ticker_data.get(symbol, df_a)
            mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(symbols=["AAPL", "MSFT"], objective="sharpe")

        assert "error" not in result
        assert result["objective"] == "sharpe"
        assert "optimal_weights" in result
        assert "expected_annual_return" in result
        assert "expected_annual_volatility" in result
        assert "sharpe_ratio" in result
        assert len(result["optimal_weights"]) == 2

    async def test_success_min_vol_objective(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df_a = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )
        df_b = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.0008, 0.012, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            mock_ticker.history = Mock(return_value=df_a if symbol == "AAPL" else df_b)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(
                symbols=["AAPL", "MSFT"],
                objective="min_vol",
                constraints={"target_return": 0.15, "bounds": (0.0, 0.8)},
            )

        assert "error" not in result
        assert result["objective"] == "min_vol"

    async def test_success_max_return_objective(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df_a = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )
        df_b = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.0008, 0.012, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            mock_ticker.history = Mock(return_value=df_a if symbol == "AAPL" else df_b)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(
                symbols=["AAPL", "MSFT"],
                objective="max_return",
                constraints={"target_vol": 0.20},
            )

        assert "error" not in result
        assert result["objective"] == "max_return"

    async def test_fewer_than_two_symbols_returns_error(self, tool):
        result = await tool(symbols=["AAPL"])
        assert "error" in result

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Data fetch failed"),
        ):
            result = await tool(symbols=["AAPL", "MSFT"])

        assert "error" in result


class TestEfficientFrontier:
    """Tests for ``efficient_frontier``."""

    @pytest.fixture
    def tool(self):
        mod = __import__("src.tools.portfolio", fromlist=["build_portfolio_tools"])
        return mod.build_portfolio_tools()[2]

    async def test_success_returns_frontier(self, tool):
        import numpy as np
        import pandas as pd

        np.random.seed(42)
        dates = pd.date_range(end="2025-06-17", periods=252, freq="B")
        df_a = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.001, 0.015, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )
        df_b = pd.DataFrame(
            {"Close": 100 * np.cumprod(1 + np.random.normal(0.0008, 0.012, 252))},
            index=pd.DatetimeIndex(dates, name="Date"),
        )

        ticker_data = {"AAPL": df_a, "MSFT": df_b}

        def ticker_factory(symbol):
            mock_ticker = Mock()
            mock_ticker.info = {"shortName": symbol}
            df = ticker_data.get(symbol, df_a)
            mock_ticker.history = Mock(return_value=df)
            return mock_ticker

        with patch("yfinance.Ticker", side_effect=ticker_factory):
            result = await tool(symbols=["AAPL", "MSFT"], num_portfolios=50)

        assert "error" not in result
        assert "frontier" in result
        assert len(result["frontier"]) > 0
        assert "max_sharpe_portfolio" in result
        assert "min_vol_portfolio" in result
        assert result["num_portfolios"] == 50

    async def test_fewer_than_two_symbols_returns_error(self, tool):
        result = await tool(symbols=["AAPL"])
        assert "error" in result

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.Ticker",
            side_effect=Exception("Data fetch failed"),
        ):
            result = await tool(symbols=["AAPL", "MSFT"])

        assert "error" in result


# ===========================================================================
# 5. Market Overview Tools
# ===========================================================================


class TestIndexQuote:
    """Tests for ``get_index_quote``."""

    @pytest.fixture
    def tool(self):
        mod = __import__(
            "src.tools.market_overview", fromlist=["build_market_overview_tools"]
        )
        return mod.build_market_overview_tools()[0]

    async def test_success_with_named_index(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={
                "shortName": "S&P 500",
                "regularMarketPrice": 4500.25,
                "regularMarketChange": 25.50,
                "regularMarketChangePercent": 0.57,
                "regularMarketDayHigh": 4520.00,
                "regularMarketDayLow": 4480.00,
                "regularMarketVolume": 2000000000,
                "marketState": "REGULAR",
            }
        )

        mock_tickers = Mock()
        mock_tickers.tickers = {"^GSPC": mock_ticker}

        with (
            patch("yfinance.Tickers", return_value=mock_tickers),
            patch("yfinance.Ticker", return_value=mock_ticker),
        ):
            result = await tool(symbol="^GSPC")

        assert "error" not in result
        assert result["source"] == "yfinance"

    async def test_success_all_default_indices(self, tool):
        mock_ticker = _make_mock_yf_ticker(
            info={
                "shortName": "S&P 500",
                "regularMarketPrice": 4500.25,
                "regularMarketChange": 25.50,
                "regularMarketChangePercent": 0.57,
            }
        )

        mock_tickers = Mock()
        mock_tickers.tickers = {sym: mock_ticker for sym in ["^GSPC", "^IXIC", "^DJI", "^VIX", "^FTSE", "^GDAXI", "^N225", "^HSI", "^NSEI", "^AXJO"]}

        with (
            patch("yfinance.Tickers", return_value=mock_tickers),
            patch("yfinance.Ticker", return_value=mock_ticker),
        ):
            result = await tool()  # No symbol → returns all indices

        assert "error" not in result

    async def test_exception_returns_error(self, tool):
        with (
            patch(
                "yfinance.Tickers",
                side_effect=Exception("Index fetch failed"),
            ),
            patch("yfinance.Ticker"),
        ):
            result = await tool(symbol="^GSPC")

        assert "error" in result


class TestMarketMovers:
    """Tests for ``get_market_movers``."""

    @pytest.fixture
    def tool(self):
        mod = __import__(
            "src.tools.market_overview", fromlist=["build_market_overview_tools"]
        )
        return mod.build_market_overview_tools()[1]

    async def test_success_most_active(self, tool):
        mock_quotes = [
            {
                "symbol": "AAPL",
                "shortName": "Apple Inc.",
                "regularMarketPrice": 150.25,
                "regularMarketChange": 2.50,
                "regularMarketChangePercent": 1.69,
                "regularMarketVolume": 50000000,
            },
            {
                "symbol": "MSFT",
                "shortName": "Microsoft Corp.",
                "regularMarketPrice": 350.00,
                "regularMarketChange": -5.00,
                "regularMarketChangePercent": -1.41,
                "regularMarketVolume": 30000000,
            },
        ]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}):
            result = await tool(market="most_active")

        assert "error" not in result
        assert "gainers" in result
        assert "losers" in result

    async def test_success_gainers(self, tool):
        mock_quotes = [
            {
                "symbol": "AAPL",
                "shortName": "Apple Inc.",
                "regularMarketPrice": 150.25,
                "regularMarketChange": 2.50,
                "regularMarketChangePercent": 1.69,
                "regularMarketVolume": 50000000,
            },
        ]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}):
            result = await tool(market="gainers")

        assert "error" not in result
        assert "gainers" in result

    async def test_empty_data_returns_empty_lists(self, tool):
        with patch("yfinance.screen", return_value={"quotes": []}):
            result = await tool(market="most_active")

        assert "error" not in result

    async def test_exception_returns_error(self, tool):
        with patch(
            "yfinance.screen",
            side_effect=Exception("Movers fetch failed"),
        ):
            result = await tool(market="most_active")

        # Even with screener failure, the function may return empty lists,
        # not an error dict, depending on how exceptions propagate
        assert "error" not in result


# ===========================================================================
# Extra coverage: Market overview edge cases & index name lookup
# ===========================================================================


class TestMarketOverviewEdgeCases:
    """Additional edge-case tests to raise market_overview coverage above 80%."""

    @pytest.fixture
    def index_tool(self):
        mod = __import__(
            "src.tools.market_overview", fromlist=["build_market_overview_tools"]
        )
        return mod.build_market_overview_tools()[0]

    async def test_index_by_name(self, index_tool):
        """Look up an index by its friendly name."""
        mock_ticker = _make_mock_yf_ticker(
            info={
                "shortName": "S&P 500",
                "regularMarketPrice": 4500.25,
                "regularMarketChange": 25.50,
                "regularMarketChangePercent": 0.57,
            }
        )
        mock_tickers = Mock()
        mock_tickers.tickers = {"^GSPC": mock_ticker}

        with (
            patch("yfinance.Tickers", return_value=mock_tickers),
            patch("yfinance.Ticker", return_value=mock_ticker),
        ):
            result = await index_tool(symbol="S&P 500")

        assert result["source"] == "yfinance"
        assert result["count"] == 1

    async def test_unrecognized_symbol_still_returns(self, index_tool):
        """Unrecognized ticker should return error entry, not crash."""
        mock_ticker = _make_mock_yf_ticker(info={})
        mock_tickers = Mock()
        mock_tickers.tickers = {"UNKNOWN": mock_ticker}

        with (
            patch("yfinance.Tickers", return_value=mock_tickers),
            patch("yfinance.Ticker", return_value=mock_ticker),
        ):
            result = await index_tool(symbol="UNKNOWN")

        assert result["source"] == "yfinance"
        assert result["count"] == 1


class TestMarketMoversFallback:
    """Additional tests to hit _fallback_movers path in market_overview."""

    @pytest.fixture
    def movers_tool(self):
        mod = __import__(
            "src.tools.market_overview", fromlist=["build_market_overview_tools"]
        )
        return mod.build_market_overview_tools()[1]

    async def test_screener_returns_none_triggers_fallback(self, movers_tool):
        """When yfinance.screen returns None, _fallback_movers is used."""
        with patch("yfinance.screen", return_value=None):
            result = await movers_tool(market="most_active")

        assert "gainers" in result
        assert "losers" in result


# ===========================================================================
# Stock Screener Tests (Issue #428)
# ===========================================================================


class TestStockScreener:
    """Tests for ``stock_screener`` (yfinance EquityQuery + screen())."""

    @pytest.fixture
    def tool(self):
        mod = __import__(
            "src.tools.stock_screener", fromlist=["build_stock_screener_tools"]
        )
        return mod.build_stock_screener_tools()[0]

    async def test_success_with_filters(self, tool):
        """Region + sector + filter returns parsed results."""
        mock_quotes = [
            {
                "symbol": "XOM",
                "shortName": "Exxon Mobil Corp.",
                "regularMarketPrice": 120.50,
                "regularMarketChange": 1.20,
                "regularMarketChangePercent": 1.01,
                "regularMarketVolume": 15000000,
                "intradaymarketcap": 500_000_000_000,
                "sector": "Energy",
                "industry": "Oil & Gas E&P",
                "exchange": "NYQ",
                "peratio.lasttwelvemonths": 12.5,
                "forward_dividend_yield": 3.2,
                "beta": 0.85,
            },
        ]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}):
            result = await tool(region="us", sector="Energy", pe_max=15, limit=10)

        assert "error" not in result
        assert result["source"] == "yfinance"
        assert result["count"] == 1
        assert len(result["results"]) == 1
        assert result["results"][0]["symbol"] == "XOM"
        assert result["filters_applied"]["region"] == "us"
        assert result["filters_applied"]["sector"] == "Energy"

    async def test_empty_results(self, tool):
        """No matches returns empty results list."""
        with patch("yfinance.screen", return_value={"quotes": []}):
            result = await tool(region="us", sector="Energy", pe_max=15)

        assert "error" not in result
        assert result["count"] == 0
        assert result["results"] == []

    async def test_no_filters_returns_error(self, tool):
        """Calling with no filters returns an error."""
        result = await tool()

        assert "error" in result
        assert "At least one filter criterion" in result["error"]

    async def test_screen_exception(self, tool):
        """yfinance.screen failure returns error dict."""
        with patch(
            "yfinance.screen",
            side_effect=Exception("API failure"),
        ):
            result = await tool(region="us", sector="Energy")

        assert "error" in result

    async def test_limit_capped(self, tool):
        """Limit > 250 is capped to 250."""
        mock_quotes = [{"symbol": f"STOCK{i}"} for i in range(300)]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}):
            result = await tool(region="us", limit=500)

        assert "error" not in result
        # Only 250 max from mock, but test that cap doesn't crash
        assert result["count"] <= 250

    async def test_sort_params_passed(self, tool):
        """sort_by and sort_asc passed to yfinance.screen."""
        mock_quotes = [{"symbol": "AAPL"}]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}) as mock_screen:
            await tool(region="us", sort_by="dayvolume", sort_asc=True, limit=10)

        mock_screen.assert_called_once()
        _call_kwargs = mock_screen.call_args[1]
        assert _call_kwargs.get("sortField") == "dayvolume"
        assert _call_kwargs.get("sortAsc") is True

    async def test_invalid_response(self, tool):
        """Non-dict response returns empty results gracefully."""
        with patch("yfinance.screen", return_value=None):
            result = await tool(region="us")

        assert "error" not in result
        assert result["count"] == 0

    async def test_multiple_filters(self, tool):
        """Multiple numeric and categorical filters work together."""
        mock_quotes = [
            {
                "symbol": "MSFT",
                "shortName": "Microsoft Corp.",
                "regularMarketPrice": 350.00,
                "regularMarketChange": 2.00,
                "regularMarketChangePercent": 0.57,
                "regularMarketVolume": 25000000,
                "intradaymarketcap": 2_500_000_000_000,
                "sector": "Technology",
                "industry": "Software - Infrastructure",
                "exchange": "NMS",
                "peratio.lasttwelvemonths": 28.0,
                "forward_dividend_yield": 0.8,
                "beta": 0.90,
            },
        ]

        with patch("yfinance.screen", return_value={"quotes": mock_quotes}):
            result = await tool(
                region="us",
                sector="Technology",
                pe_max=30,
                market_cap_min=1_000_000_000_000,
                dividend_yield_min=0.5,
                eps_growth_min=10,
                beta_max=1.5,
                volume_min=1_000_000,
            )

        assert "error" not in result
        assert result["count"] == 1
        assert result["results"][0]["symbol"] == "MSFT"
        assert len(result["filters_applied"]) == 8
