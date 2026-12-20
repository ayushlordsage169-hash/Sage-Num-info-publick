from flask import Flask, request, jsonify
import phonenumbers
from phonenumbers import (
    NumberParseException,
    PhoneNumberFormat,
    number_type,
    PhoneNumberType,
    region_code_for_number,
)
import os

app = Flask(__name__)

app.config["JSON_SORT_KEYS"] = False

API_VERSION = "2.0.0"


def response(data, status=200):
    return jsonify({
        "success": status < 400,
        "api_version": API_VERSION,
        "data": data
    }), status


@app.route("/", methods=["GET"])
def home():
    return response({
        "message": "Welcome to Sage Number Info API",
        "version": API_VERSION,
        "endpoints": {
            "number_info": "/sage_info?number=PHONE_NUMBER",
            "health": "/health"
        }
    })


@app.route("/health", methods=["GET"])
def health():
    return response({
        "status": "operational",
        "service": "Sage Number Info API"
    })


@app.route("/sage_info", methods=["GET"])
def number_info():

    phone_number = request.args.get("number", "").strip()

    if not phone_number:
        return response({
            "error": "Missing phone number parameter"
        }, 400)

    try:
        parsed = phonenumbers.parse(
            phone_number,
            "IN" if not phone_number.startswith("+") else None
        )

        if not phonenumbers.is_possible_number(parsed):
            return response({
                "error": "Impossible phone number format"
            }, 400)

        if not phonenumbers.is_valid_number(parsed):
            return response({
                "error": "Invalid phone number"
            }, 400)

        region = region_code_for_number(parsed)

        number_types = {
            PhoneNumberType.MOBILE: "Mobile",
            PhoneNumberType.FIXED_LINE: "Fixed Line",
            PhoneNumberType.FIXED_LINE_OR_MOBILE:
                "Fixed Line or Mobile",
            PhoneNumberType.TOLL_FREE: "Toll Free",
            PhoneNumberType.VOIP: "VoIP",
            PhoneNumberType.UNKNOWN: "Unknown"
        }

        phone_type = number_type(parsed)

        data = {
            "international_format":
                phonenumbers.format_number(
                    parsed,
                    PhoneNumberFormat.INTERNATIONAL
                ),

            "national_format":
                phonenumbers.format_number(
                    parsed,
                    PhoneNumberFormat.NATIONAL
                ),

            "e164_format":
                phonenumbers.format_number(
                    parsed,
                    PhoneNumberFormat.E164
                ),

            "country_code": parsed.country_code,

            "region": region,

            "number_type":
                number_types.get(phone_type, "Other"),

            "is_valid": True,

            "is_possible": True
        }

        return response(data)

    except NumberParseException:
        return response({
            "error": "Unable to parse phone number"
        }, 400)

    except Exception:
        app.logger.exception("Number information error")

        return response({
            "error": "Internal server error"
        }, 500)


if __name__ == "__main__":

    port = int(os.getenv("PORT", 5000))

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False
    )
