from fastapi import FastAPI
from fastapi.responses import JSONResponse
import requests

app = FastAPI()

UPSTREAM = "https://api.unknowns.app/api/lookup"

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
            params={"number": num},
            headers=HEADERS,
            timeout=20,
            verify=True
        )
        r.raise_for_status()
        data = r.json()
    except requests.exceptions.RequestException as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except ValueError as e:
        return JSONResponse({"error": "bad_json", "detail": str(e)}, status_code=502)

    return {
        "number": num,
        "found": data.get("found", False),
        "name": (data.get("names") or [None])[0],
        "father_name": (data.get("father_names") or [None])[0],
        "address": (data.get("addresses") or [None])[0],
        "alt_numbers": [p for p in data.get("phones", []) if p != num],
        "regions": data.get("regions", []),
        "raw": data
    }

@app.get("/health")
def health():
    return {"status": "ok"}
