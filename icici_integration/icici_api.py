from __future__ import annotations

import os
import json
import base64
import datetime
from functools import lru_cache
from typing import Tuple, Any, Dict, Optional

import requests
import frappe
from frappe import _

from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, padding as sym_padding
from cryptography.hazmat.primitives.asymmetric import padding as asym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


# ---------------------------------------------------------------------------
# DEFAULTS
# ---------------------------------------------------------------------------

DEFAULT_ICICI_URL = "https://apibankingonesandbox.icicibank.in/api/v1/composite-validation"
DEFAULT_X_PRIORITY = "0010"
DEFAULT_SERVICE = "IMPS_NAME_INQUIRY"


# ---------------------------------------------------------------------------
# SMALL UTILS
# ---------------------------------------------------------------------------

def _mask(value: str, keep_last: int = 4) -> str:
    """Mask a sensitive string, keeping only last N chars."""
    s = str(value or "")
    if not s:
        return ""
    if len(s) <= keep_last:
        return "*" * len(s)
    return ("*" * (len(s) - keep_last)) + s[-keep_last:]


def _new_tran_ref() -> str:
    """
    Generate a reasonably unique transaction reference.
    Format: YYYYMMDDHHMMSSmmm + 4 random chars
    """
    now = frappe.utils.now_datetime()
    millis = int(now.microsecond / 1000)
    rand = frappe.generate_hash(length=4)
    return now.strftime("%Y%m%d%H%M%S") + f"{millis:03d}" + rand


# ---------------------------------------------------------------------------
# CONFIG HELPERS
# ---------------------------------------------------------------------------

def get_icici_config() -> Dict[str, str]:
    """
    Read ICICI config from site_config.json (frappe.conf).

    Required keys:
      - icici_api_key
      - icici_retailer_code
      - icici_pass_code
      - icici_channel
      - icici_bcid

    Optional keys:
      - icici_url
      - icici_x_priority
      - icici_service
      - icici_oaep_hashing_algorithm (default "NONE" unless ICICI specifies)
    """
    conf = getattr(frappe, "conf", {}) or {}

    url = conf.get("icici_url") or DEFAULT_ICICI_URL
    api_key = conf.get("icici_api_key") or ""
    x_priority = conf.get("icici_x_priority") or DEFAULT_X_PRIORITY
    service = conf.get("icici_service") or DEFAULT_SERVICE

    retailer_code = conf.get("icici_retailer_code") or ""
    pass_code = conf.get("icici_pass_code") or ""
    channel = conf.get("icici_channel") or ""
    bcid = conf.get("icici_bcid") or ""

    # Some ICICI docs show "NONE"; others may require "SHA256".
    oaep_hashing_algorithm = conf.get("icici_oaep_hashing_algorithm") or "NONE"

    missing = []
    if not api_key:
        missing.append("icici_api_key")
    if not retailer_code:
        missing.append("icici_retailer_code")
    if not pass_code:
        missing.append("icici_pass_code")
    if not channel:
        missing.append("icici_channel")
    if not bcid:
        missing.append("icici_bcid")

    if missing:
        frappe.throw(
            _("ICICI configuration missing in site_config.json: {0}").format(", ".join(missing)),
            title=_("ICICI Integration Error"),
        )

    return {
        "url": url,
        "api_key": api_key,
        "x_priority": x_priority,
        "service": service,
        "retailer_code": retailer_code,
        "pass_code": pass_code,
        "channel": channel,
        "bcid": bcid,
        "oaep_hashing_algorithm": oaep_hashing_algorithm,
    }


# ---------------------------------------------------------------------------
# CERTIFICATE LOADING
# ---------------------------------------------------------------------------

def get_cert_path() -> str:
    """
    Absolute path to icici_cert.pem inside app:
      apps/icici_integration/icici_integration/icici_cert.pem
    """
    app_root = frappe.get_app_path("icici_integration")
    return os.path.join(app_root, "icici_integration", "icici_cert.pem")


@lru_cache(maxsize=1)
def load_icici_public_key():
    """
    Load ICICI's public key from icici_cert.pem (X.509 certificate).
    Cached per worker process.
    """
    cert_path = get_cert_path()
    if not os.path.exists(cert_path):
        frappe.throw(
            _("ICICI certificate not found at {0}").format(cert_path),
            title=_("ICICI Integration Error"),
        )

    with open(cert_path, "rb") as f:
        data = f.read()

    cert = x509.load_pem_x509_certificate(data, backend=default_backend())
    return cert.public_key()


# ---------------------------------------------------------------------------
# ENCRYPTION HELPERS
# ---------------------------------------------------------------------------

def encrypt_inner_payload(inner_body: Dict[str, Any], request_id: str, service: str, oaep_hashing_algorithm: str) -> Dict[str, Any]:
    """
    Encrypt the inner JSON payload using:
    - AES-256-CBC with PKCS7 padding
    - AES key encrypted using ICICI RSA public key (OAEP SHA-256)
    """
    plaintext = json.dumps(inner_body, separators=(",", ":")).encode("utf-8")

    aes_key = os.urandom(32)   # AES-256
    iv = os.urandom(16)        # 16 bytes for CBC

    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()

    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv), backend=default_backend())
    encryptor = cipher.encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()

    pubkey = load_icici_public_key()
    encrypted_key = pubkey.encrypt(
        aes_key,
        asym_padding.OAEP(
            mgf=asym_padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )

    return {
        "requestId": request_id,
        "service": service,
        "encryptedKey": base64.b64encode(encrypted_key).decode("ascii"),
        "encryptedData": base64.b64encode(ciphertext).decode("ascii"),
        "oaepHashingAlgorithm": oaep_hashing_algorithm,  # keep configurable
        "iv": base64.b64encode(iv).decode("ascii"),
        "clientInfo": "",
        "optionalParam": "",
    }


# ---------------------------------------------------------------------------
# CORE CALL TO ICICI
# ---------------------------------------------------------------------------

def call_icici_name_inquiry(
    bene_acc: str,
    bene_ifsc: str,
    rem_name: str,
    rem_mobile: str,
    tran_ref: Optional[str] = None,
) -> Tuple[bool, int, Any]:
    """
    Builds inner JSON, encrypts, calls ICICI API.
    Returns (success_flag, http_status, parsed_json_or_text).
    """
    cfg = get_icici_config()
    url = cfg["url"]
    api_key = cfg["api_key"]
    x_priority = cfg["x_priority"]
    service = cfg["service"]

    if not tran_ref:
        tran_ref = _new_tran_ref()

    inner = {
        "BeneAccNo": bene_acc,
        "BeneIFSC": bene_ifsc,
        "TranRefNo": tran_ref,
        "PaymentRef": "IMPSTransfer",
        "RemName": rem_name,
        "RemMobile": rem_mobile,
        "RetailerCode": cfg["retailer_code"],
        "PassCode": cfg["pass_code"],
        "TransactionDate": tran_ref,
        "Channel": cfg["channel"],
        "BcID": cfg["bcid"],
    }

    logger = frappe.logger("icici_integration")
    # Log only safe information
    logger.info(
        "ICICI request prepared tran_ref=%s bene_acc=%s ifsc=%s rem_mobile=%s",
        tran_ref,
        _mask(bene_acc),
        bene_ifsc,
        _mask(rem_mobile),
    )

    try:
        envelope = encrypt_inner_payload(
            inner_body=inner,
            request_id=tran_ref,
            service=service,
            oaep_hashing_algorithm=cfg["oaep_hashing_algorithm"],
        )
    except Exception as e:
        frappe.throw(
            _("Failed to encrypt payload for ICICI: {0}").format(e),
            title=_("ICICI Integration Error"),
        )

    headers = {
        "Content-Type": "application/json",
        "accept": "application/json",
        "apikey": api_key,
        "x-priority": x_priority,
    }

    try:
        resp = requests.post(url, json=envelope, headers=headers, timeout=60)
    except Exception as e:
        frappe.throw(
            _("Error calling ICICI API: {0}").format(e),
            title=_("ICICI Integration Error"),
        )

    status = resp.status_code
    try:
        resp_json = resp.json()
    except Exception:
        resp_json = resp.text

    logger.info("ICICI response tran_ref=%s http_status=%s", tran_ref, status)

    return bool(resp.ok), status, resp_json


# ---------------------------------------------------------------------------
# PUBLIC API ENDPOINT – FOR POSTMAN / OTHER SYSTEMS
# ---------------------------------------------------------------------------
# NOTE: Safer to keep allow_guest=False.
# If you MUST allow guest, change to: @frappe.whitelist(allow_guest=True)
# but then you should implement token validation / IP allowlist / throttling.

@frappe.whitelist()
def icici_name_inquiry(
    BeneAccNo: str,
    BeneIFSC: str,
    RemName: str,
    RemMobile: str,
    TranRefNo: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Call from Postman:
      POST /api/method/icici_integration.icici_api.icici_name_inquiry

    JSON body:
    {
      "BeneAccNo": "1234567890",
      "BeneIFSC": "ICIC0000011",
      "RemName": "Your Company",
      "RemMobile": "9999988888",
      "TranRefNo": "optional"
    }
    """
    bene_acc = (BeneAccNo or "").strip()
    bene_ifsc = (BeneIFSC or "").strip()
    rem_name = (RemName or "").strip()
    rem_mobile = (RemMobile or "").strip()

    if not bene_acc or not bene_ifsc or not rem_name or not rem_mobile:
        frappe.throw(
            _("BeneAccNo, BeneIFSC, RemName and RemMobile are required."),
            title=_("ICICI Integration Error"),
        )

    ok, http_status, resp_json = call_icici_name_inquiry(
        bene_acc=bene_acc,
        bene_ifsc=bene_ifsc,
        rem_name=rem_name,
        rem_mobile=rem_mobile,
        tran_ref=TranRefNo,
    )

    return {
        "success": ok,
        "http_status": http_status,
        "icici_response": resp_json,  # ICICI may return encrypted/structured JSON
    }


# ---------------------------------------------------------------------------
# SUPPLIER HELPER – VERIFY BANK FROM SUPPLIER FIELDS
# ---------------------------------------------------------------------------

@frappe.whitelist()
def verify_supplier_bank(supplier: str) -> Dict[str, Any]:
    """
    Verify the bank account of a Supplier using ICICI IMPS Name Inquiry.

    Supplier fields expected:
      - custom_bank_account_number
      - custom_bank_ifsc_code
      - (optional) custom_bank_account_details (Link to Bank Account)

    Optional Supplier fields (write-back if exist):
      - custom_bank_verified (Check)
      - custom_icici_account_name (Data)
      - custom_icici_verified_on (Datetime)
      - custom_icici_raw_response (Long Text)
      - custom_icici_status (Data)
    """
    doc = frappe.get_doc("Supplier", supplier)

    bene_acc = (doc.get("custom_bank_account_number") or "").strip()
    bene_ifsc = (doc.get("custom_bank_ifsc_code") or "").strip()

    # Optional fallback from Bank Account doctype
    bank_link = (doc.get("custom_bank_account_details") or "").strip()
    if bank_link and (not bene_acc or not bene_ifsc):
        try:
            bank_doc = frappe.get_doc("Bank Account", bank_link)
            if not bene_acc:
                bene_acc = (bank_doc.get("bank_account_no") or "").strip()
            if not bene_ifsc:
                bene_ifsc = (
                    (bank_doc.get("custom_ifsc") or "").strip()
                    or (bank_doc.get("ifsc_code") or "").strip()
                )
        except Exception:
            # continue with Supplier fields only
            pass

    if not bene_acc or not bene_ifsc:
        frappe.throw(
            _(
                "Bank Account Number / IFSC is missing. "
                "Please fill Bank Account Number and Bank IFSC Code on Supplier."
            ),
            title=_("ICICI Bank Verification"),
        )

    rem_name = (doc.supplier_name or supplier).strip()
    rem_mobile = doc.get("mobile_no") or doc.get("phone") or "9999999999"
    rem_mobile = str(rem_mobile).strip()

    tran_ref = _new_tran_ref()

    ok, http_status, resp_json = call_icici_name_inquiry(
        bene_acc=bene_acc,
        bene_ifsc=bene_ifsc,
        rem_name=rem_name,
        rem_mobile=rem_mobile,
        tran_ref=tran_ref,
    )

    # ---- Interpret response lightly (adjust when you see real ICICI response format) ----
    match_flag = None
    bene_name = None

    if isinstance(resp_json, dict):
        data_block = resp_json.get("data") or resp_json.get("response") or resp_json
        if isinstance(data_block, dict):
            bene_name = (
                data_block.get("BeneName")
                or data_block.get("beneName")
                or data_block.get("accountName")
            )
            match_flag = (
                data_block.get("matchFlag")
                or data_block.get("beneNameMatch")
                or data_block.get("status")
                or resp_json.get("status")
            )

    meta = doc.meta

    # Save raw ICICI response
    if meta.has_field("custom_icici_raw_response"):
        doc.db_set("custom_icici_raw_response", frappe.as_json(resp_json), commit=False)

    # Save verification timestamp
    if meta.has_field("custom_icici_verified_on"):
        doc.db_set("custom_icici_verified_on", frappe.utils.now_datetime(), commit=False)

    # Save beneficiary name
    if meta.has_field("custom_icici_account_name"):
        doc.db_set("custom_icici_account_name", bene_name or "", commit=False)

    # Mark verified flag
    if meta.has_field("custom_bank_verified"):
        doc.db_set("custom_bank_verified", 1 if ok else 0, commit=False)

    # Save status text
    if meta.has_field("custom_icici_status"):
        status_text = f"HTTP {http_status}"
        if match_flag:
            status_text += f" | Match: {match_flag}"
        doc.db_set("custom_icici_status", status_text, commit=False)

    frappe.db.commit()

    message = f"ICICI verification call {'succeeded' if ok else 'failed'} (HTTP {http_status})."
    if ok and bene_name:
        message += f" Beneficiary Name: {bene_name}"

    return {
        "success": ok,
        "http_status": http_status,
        "tran_ref": tran_ref,
        "match_flag": match_flag,
        "beneficiary_name": bene_name,
        "message": message,
        "icici_response": resp_json,
    }
