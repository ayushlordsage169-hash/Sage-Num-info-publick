from fastapi import FastAPI
from fastapi.responses import JSONResponse
import httpx

app = FastAPI()

@app.get("/sage_info")
async def sage_info(num: str):
    async with httpx.AsyncClient(timeout=20) as client:
        try:
            r = await client.get(
                "https://api.unknowns.app/api/lookup",
                params={"number": num}
            )
            r.raise_for_status()
            data = r.json()
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=502)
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
