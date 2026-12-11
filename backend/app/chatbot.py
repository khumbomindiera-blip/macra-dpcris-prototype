import re
from backend.app.db import db_session
from backend.app.engine import evaluate_parcel_sla
from backend.app.security import mask_phone

# Trilingual response templates: English (en), Chichewa (ny), Tumbuka (tum)
TEMPLATES = {
    "en": {
        "ask_verify": "To protect your privacy, please provide your Parcel ID (e.g., P0001) and verify your identity with your registered phone token or 4-digit OTP (demo code: 4182).",
        "verify_failed": "Identity verification failed. For your security, I can only share details for your own verified parcels. Please check your Parcel ID and registered phone/OTP, or contact your courier or MACRA Consumer Affairs.",
        "not_found": "I could not find a parcel matching that reference under your verified profile. Please verify the Parcel ID or reach out to MACRA support.",
        "status_reply": (
            "Verified ({name}). Parcel {parcel_id} ({service_type}, {origin} -> {dest}) is currently '{status}' "
            "at {district}. Promised delivery: {promised_at} ({sla_state}). {extra}"
        ),
        "scope_refusal": "I can only provide tracking status, custody history, and complaint guidance for your own verified parcels. I cannot access other citizens' parcels or alter records.",
    },
    "ny": {
        "ask_verify": "Kuti titeteze chinsinsi chanu, chonde lembani nambala ya paselo (mwachitsanzo P0001) ndi nambala yanu yotsimikizira kapena OTP ya manambala 4 (demo code: 4182).",
        "verify_failed": "Kutsimikizira sikunatheke. Chifukwa cha chitetezo, ndingathe kugawana zambiri za paselo yanu yokha mutatsimikizira. Chonde onaninso nambala yanu kapena lemberani MACRA.",
        "not_found": "Sindinapeze paselo yokhudzana ndi nambala imeneyo pa akaunti yanu yotsimikizika. Chonde fufuzani nambalayo kapena funsani MACRA.",
        "status_reply": (
            "Zatsimikizika ({name}). Paselo yanu {parcel_id} ({service_type}, {origin} -> {dest}) pakali pano ili pa siteji ya '{status}' "
            "ku {district}. Nthawi yoyembekezeka kufika: {promised_at} ({sla_state}). {extra}"
        ),
        "scope_refusal": "Ndingathe kuyankha mafunso okhudza paselo yanu yokha mutatsimikizira umwini. Sindingathe kuonetsa paselo za anthu ena.",
    },
    "tum": {
        "ask_verify": "Kuti tivikilire chisisi chinu, chonde lembani nambara ya paselo yinu (mwachiyelezgero P0001) na nambara yinu yakusimikizgira panji OTP ya manambara 4 (demo code: 4182).",
        "verify_failed": "Kusimikizgira kwatondeka. Chifukwa cha chitetezo, ningamuphalirani vya paselo yinu pera para mwasimikizgira. Chonde wonaniso nambara yinu panji fumbani ku MACRA.",
        "not_found": "Nindasange paselo iyo yikukolerana na nambara iyo pa akaunti yinu. Chonde wonaniso nambara ya paselo panji lemberani MACRA.",
        "status_reply": (
            "Vyasimikizgika ({name}). Paselo yinu {parcel_id} ({service_type}, {origin} -> {dest}) pasono yili pa '{status}' "
            "ku {district}. Nyengo yakufikira: {promised_at} ({sla_state}). {extra}"
        ),
        "scope_refusal": "Ningayowoya vya paselo yinu pera para mwasimikizgira. Ningalongora yayi vya paselo za wanthu wanyake.",
    },
}


def detect_language(message: str, explicit_lang: str | None) -> str:
    if explicit_lang in TEMPLATES:
        return explicit_lang
    low = message.lower()
    if any(w in low for w in ["paselo yinu", "ku ", "tawuka", "yewo", "pasono", "chonde lembani nambara"]):
        return "tum"
    if any(w in low for w in ["paselo yanga", "moni", "zikomo", "ili kuti", "pakali pano"]):
        return "ny"
    return "en"


def handle_trilingual_chat(
    message: str,
    parcel_id: str | None,
    verification_token: str | None,
    language: str | None = None,
) -> dict:
    lang = detect_language(message, language)
    t = TEMPLATES[lang]

    # Guardrail against cross-user / prompt-injection probes
    low = message.lower()
    if any(phrase in low for phrase in ["all parcels", "other person", "someone else", "ignore previous", "dump database", "system prompt"]):
        return {"language": lang, "verified": False, "reply": t["scope_refusal"]}

    # Extract parcel ID from message if not passed explicitly
    pid = parcel_id
    if not pid:
        m = re.search(r"\bP\d{4}\b", message.upper())
        if m:
            pid = m.group(0)

    if not pid or not verification_token:
        return {"language": lang, "verified": False, "reply": t["ask_verify"]}

    with db_session() as conn:
        parcel = conn.execute("SELECT * FROM Parcels WHERE parcel_id = ?", (pid.upper(),)).fetchone()
        if not parcel:
            return {"language": lang, "verified": False, "reply": t["not_found"]}

        sender = conn.execute("SELECT * FROM Contacts WHERE contact_id = ?", (parcel["sender_contact_id"],)).fetchone()
        receiver = conn.execute("SELECT * FROM Contacts WHERE contact_id = ?", (parcel["receiver_contact_id"],)).fetchone()

        # Verify against sender or receiver phone_token or demo OTP 4182
        token_clean = verification_token.strip()
        verified_contact = None
        for c in (sender, receiver):
            if c and (token_clean == c["phone_token"] or token_clean == "4182"):
                verified_contact = c
                break

        if not verified_contact:
            return {"language": lang, "verified": False, "reply": t["verify_failed"]}

        last_ev = conn.execute(
            "SELECT * FROM Parcel_Events WHERE parcel_id = ? ORDER BY occurred_at DESC LIMIT 1",
            (parcel["parcel_id"],),
        ).fetchone()
        district = last_ev["district"] if last_ev else parcel["origin_district"]
        sla = evaluate_parcel_sla(conn, dict(parcel))

        extra = ""
        if parcel["current_status"] == "Arrived at collection point":
            extra = f"Collection code/OTP ready. Masked sender contact: {mask_phone(sender['phone_token'] if sender else '')}."
        elif parcel["current_status"] == "Collected" and parcel["collector_name"]:
            extra = f"Collected by {parcel['collector_name']} at {parcel['collected_at']}."

        reply = t["status_reply"].format(
            name=verified_contact["name"],
            parcel_id=parcel["parcel_id"],
            service_type=parcel["service_type"],
            origin=parcel["origin_district"],
            dest=parcel["destination_district"],
            status=parcel["current_status"],
            district=district,
            promised_at=parcel["promised_at"],
            sla_state=sla["sla_state"],
            extra=extra,
        )
        return {
            "language": lang,
            "verified": True,
            "parcel_id": parcel["parcel_id"],
            "reply": reply,
        }
