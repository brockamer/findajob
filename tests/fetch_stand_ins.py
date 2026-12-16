"""Shared test data: the stand-in lines the JD fetch stores when it got no posting (#1517)."""

# Every stand-in the JD fetch stores when it got no posting (#1517). Most are past the
# 30-character floor, so only the stand-in check keeps them from the scorer.
FETCH_STAND_INS = [
    "[No description available]",
    "[No URL available]",
    "[ERROR fetching JD: URL not allowed]",
    "[ERROR fetching JD: too many redirects]",
    "[ERROR fetching JD: HTTPSConnectionPool(host='jobs.example.com', port=443): Max retries exceeded\n"
    "Caused by NewConnectionError('Failed to establish a new connection')]",
    "[LinkedIn JD unavailable — no api_id or get request failed]",
    "  \n[ERROR fetching JD: read timed out after 20 seconds]\n ",
]
