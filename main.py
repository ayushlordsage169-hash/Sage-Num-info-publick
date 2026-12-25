from fastapi import FastAPI
from fastapi.responses import JSONResponse
import requests

app = FastAPI()

UPSTREAM = "https://icmr-hitek-search-api.vercel.app/search"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
    "Accept": "application/json",
    "Connection": "close"
}

@app.get("/sage_info")
def sage_info(num: str):
    try:
        r = requests.get(
            UPSTREAM,
            params={"q": num, "limit": 10},
            headers=HEADERS,
            timeout=20
        )
        r.raise_for_status()
        data = r.json()
    except requests.exceptions.RequestException as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except ValueError as e:
        return JSONResponse({"error": "bad_json", "detail": str(e)}, status_code=502)

    matches = data.get("matches") or data.get("results") or []
    first = matches[0] if matches else {}

    return {
        "number": num,
        "found": bool(matches),
        "name": first.get("name"),
        "father_name": first.get("fname") or first.get("father_name"),
        "address": first.get("address"),
        "alt_numbers": [first.get("alt")] if first.get("alt") else [],
        "circle": first.get("circle"),
        "raw": data
    }

@app.get("/health")
def health():
    return {"status": "ok"}
