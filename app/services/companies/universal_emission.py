"""Alta de voucher Universal. El cobro lo hace la pasarela simulada."""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from app.core.config import get_settings, get_universal_destinos
from app.services.companies.universal import universal_coverage_end

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = 60.0
_NATIONAL_DESTINATION = 1
_RESIDENCE = "ARGENTINA"
_CHANNEL = "Turismo"
_DOCUMENT_TYPES = {
    "dni": "DNI",
    "passport": "Pasaporte",
    "cuit": "Otros",
}
_ALTA_ACTION = "document/http://siebel.com/CustomUI:Alta_Voucher_Operation"
_COBRO_ACTION = "document/http://siebel.com/CustomUI:Alta_Voucher_GestionCobro_Oper"
_LINK_ACTION = "document/http://siebel.com/CustomUI:SolicitudLinkCobroOper"
_QUERY_ACTION = "document/http://siebel.com/CustomUI:queryVoucherLite"
_PORTAL_ACTION = "document/http://siebel.com/CustomUI:QueryVoucherPortalOper"
_BAJA_ACTION = "document/http://siebel.com/marketing/leads:LeadServiceRetireLead"
_PDF_ACTION = "document.rpc/http://siebel.com/CustomUI:SendReportOper"
_OK_MESSAGES = {"ok", "success"}
_LANG = {"es": "ESN", "en": "ENU", "pt": "PTB"}


class UniversalEmissionError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.http_status: int | None = None
        self.request_body: dict[str, Any] | None = None
        self.response_body: dict[str, Any] | None = None


@dataclass
class UniversalPassengerDraft:
    first_name: str
    last_name: str
    birth_date: date
    document_type: str
    document_number: str
    email: str | None


@dataclass
class UniversalVoucher:
    number: str
    status_code: int
    request_body: dict[str, Any]
    response_body: dict[str, Any]


@dataclass
class UniversalCharge:
    """Voucher pendiente y link de la pasarela de Universal."""

    number: str
    payment_link: str
    voucher_status: str
    status_code: int
    request_body: dict[str, Any]
    response_body: dict[str, Any]


@dataclass
class UniversalCollectedPayment:
    operation_num: str
    status: str
    payment_link: str


@dataclass
class UniversalVoucherState:
    voucher_status: str
    voucher_sub_status: str
    payments: list[UniversalCollectedPayment]
    status_code: int
    response_body: dict[str, Any]


def universal_charge(
    destination_id: int,
    amount_usd: Decimal,
    amount_local: Decimal | None,
) -> tuple[str, Decimal, str]:
    """Moneda de lista, precio y destino SOAP. Nacional cobra en pesos."""
    destinos = get_universal_destinos(get_settings())
    destino = destinos.get(destination_id)
    if not destino:
        raise UniversalEmissionError(400, "Ese destino no está habilitado para Universal")
    if destination_id == _NATIONAL_DESTINATION:
        if amount_local is None or amount_local <= 0:
            raise UniversalEmissionError(
                400,
                "El destino nacional requiere el precio en pesos",
            )
        return "ARS", amount_local, destino
    if amount_usd <= 0:
        raise UniversalEmissionError(400, "Falta el precio en dólares")
    return "USD", amount_usd, destino


def document_type_name(document_type: str) -> str:
    mapped = _DOCUMENT_TYPES.get(document_type.strip().lower())
    if mapped is None:
        raise UniversalEmissionError(400, "El tipo de documento no es válido para Universal")
    return mapped


def _seller_for_alta(seller_code: str) -> str:
    """Código de la agencia. Si no tiene, UNIVERSAL_VENDEDOR. Si tampoco, el usuario SOAP."""
    settings = get_settings()
    return seller_code.strip() or settings.universal_vendedor.strip() or settings.universal_username


def emit_universal_voucher(
    *,
    lead_id: str,
    control_number: str,
    organization_id: str,
    plan_name: str,
    destination: str,
    currency: str,
    amount: Decimal,
    departure_date: date,
    return_date: date,
    trip_type: str,
    passengers: list[UniversalPassengerDraft],
    seller_code: str = "",
    client: httpx.Client | None = None,
) -> UniversalVoucher:
    settings = get_settings()
    if not settings.universal_username or not settings.universal_password:
        raise UniversalEmissionError(502, "Faltan las credenciales de Universal")
    if not settings.universal_convenio.strip():
        raise UniversalEmissionError(502, "Falta el convenio de Universal")
    if not organization_id.strip():
        raise UniversalEmissionError(400, "Falta la organización de Universal")
    vendedor = _seller_for_alta(seller_code)
    coverage_end = universal_coverage_end(trip_type, departure_date, return_date)
    issued_on = date.today()
    request_body = {
        "lead_id": lead_id,
        "control_number": control_number,
        "organization_id": organization_id,
        "seller_code": vendedor,
        "plan_name": plan_name,
        "destination": destination,
        "currency": currency,
        "amount": str(amount),
        "departure_date": departure_date.isoformat(),
        "return_date": coverage_end.isoformat(),
        "passengers": len(passengers),
    }
    envelope = _alta_envelope(
        username=settings.universal_username,
        password=settings.universal_password,
        convenio=settings.universal_convenio.strip(),
        lead_id=lead_id,
        control_number=control_number,
        organization_id=organization_id.strip(),
        seller_code=vendedor,
        plan_name=plan_name,
        destination=destination,
        currency=currency,
        amount=amount,
        issued_on=issued_on,
        departure_date=departure_date,
        return_date=coverage_end,
        passengers=passengers,
    )
    try:
        raw, status_code = _post(settings.universal_soap_url, envelope, _ALTA_ACTION, client)
    except UniversalEmissionError as exc:
        exc.request_body = request_body
        raise
    root = _parse_xml(raw)
    error = _text(root, "ErrorMsg")
    number = _text(root, "NroVoucher")
    response_body = {"error": error, "voucher_number": number, "body": raw[:4000]}
    if error.upper() != "OK" or not number:
        exc = UniversalEmissionError(502, error or "Universal no emitió el voucher")
        exc.http_status = status_code
        exc.request_body = request_body
        exc.response_body = response_body
        raise exc
    return UniversalVoucher(
        number=number,
        status_code=status_code,
        request_body=request_body,
        response_body=response_body,
    )


def open_universal_charge(
    *,
    lead_id: str,
    control_number: str,
    organization_id: str,
    plan_name: str,
    destination: str,
    currency: str,
    amount: Decimal,
    departure_date: date,
    return_date: date,
    trip_type: str,
    passengers: list[UniversalPassengerDraft],
    seller_code: str = "",
    callback_url: str = "",
    client: httpx.Client | None = None,
) -> UniversalCharge:
    """Crea el voucher pendiente y devuelve el link. Universal no envía el mail."""
    settings = _require_universal_settings()
    if not organization_id.strip():
        raise UniversalEmissionError(400, "Falta la organización de Universal")
    if not plan_name.strip():
        raise UniversalEmissionError(400, "Falta el nombre de producto de Universal")
    vendedor = _seller_for_alta(seller_code)
    coverage_end = universal_coverage_end(trip_type, departure_date, return_date)
    issued_on = date.today()
    request_body = {
        "lead_id": lead_id,
        "control_number": control_number,
        "organization_id": organization_id,
        "seller_code": vendedor,
        "plan_name": plan_name,
        "destination": destination,
        "currency": currency,
        "amount": str(amount),
        "callback": bool(callback_url.strip()),
        "passengers": len(passengers),
    }
    envelope = _cobro_envelope(
        username=settings.universal_username,
        password=settings.universal_password,
        convenio=settings.universal_convenio.strip(),
        lead_id=lead_id,
        control_number=control_number,
        organization_id=organization_id.strip(),
        seller_code=vendedor,
        plan_name=plan_name.strip(),
        destination=destination,
        currency=currency,
        amount=amount,
        issued_on=issued_on,
        departure_date=departure_date,
        return_date=coverage_end,
        passengers=passengers,
        callback_url=callback_url.strip(),
    )
    try:
        raw, status_code = _post(settings.universal_soap_url, envelope, _COBRO_ACTION, client)
    except UniversalEmissionError as exc:
        exc.request_body = request_body
        raise
    root = _parse_xml(raw)
    error_code = _text(root, "ErrorCode")
    error = _text(root, "ErrorMsg")
    number = _text(root, "NroVoucher")
    link = _text(root, "LinkCobro")
    voucher_status = _text(root, "EstadoVoucher")
    response_body = {
        "error_code": error_code,
        "error": error,
        "voucher_number": number,
        "voucher_status": voucher_status,
        "payment_link": link,
        "body": raw[:4000],
    }
    if not _accepted(error_code, error) or not number or not link:
        exc = UniversalEmissionError(502, error or "Universal no abrió el cobro")
        exc.http_status = status_code
        exc.request_body = request_body
        exc.response_body = response_body
        raise exc
    return UniversalCharge(
        number=number,
        payment_link=link,
        voucher_status=voucher_status,
        status_code=status_code,
        request_body=request_body,
        response_body=response_body,
    )


def refresh_universal_charge_link(
    *,
    voucher_number: str,
    organization_id: str,
    email: str = "",
    callback_url: str = "",
    client: httpx.Client | None = None,
) -> str:
    """Pide otro link cuando el anterior venció."""
    settings = _require_universal_settings()
    if not voucher_number.strip() or not organization_id.strip():
        raise UniversalEmissionError(400, "Falta el voucher de Universal")
    envelope = _link_envelope(
        username=settings.universal_username,
        password=settings.universal_password,
        voucher_number=voucher_number.strip(),
        organization_id=organization_id.strip(),
        email=email.strip(),
        callback_url=callback_url.strip(),
    )
    raw, status_code = _post(settings.universal_soap_url, envelope, _LINK_ACTION, client)
    root = _parse_xml(raw)
    error_code = _text(root, "Error_spcCode") or _text(root, "ErrorCode")
    error = _text(root, "Error_spcMessage") or _text(root, "ErrorMsg")
    link = _text(root, "LinkCobro")
    if not _accepted(error_code, error) or not link:
        exc = UniversalEmissionError(502, error or "Universal no renovó el link de cobro")
        exc.http_status = status_code
        exc.response_body = {"error_code": error_code, "error": error, "body": raw[:4000]}
        raise exc
    return link


def fetch_universal_voucher_state(
    *,
    voucher_number: str,
    organization_id: str,
    control_number: str,
    client: httpx.Client | None = None,
) -> UniversalVoucherState:
    """Estado del voucher y de sus cobros. No alcanza con el aviso del webhook."""
    settings = _require_universal_settings()
    if not voucher_number.strip() or not organization_id.strip():
        raise UniversalEmissionError(400, "Falta el voucher de Universal")
    envelope = _query_envelope(
        username=settings.universal_username,
        password=settings.universal_password,
        organization_id=organization_id.strip(),
        voucher_number=voucher_number.strip(),
        control_number=control_number.strip(),
    )
    raw, status_code = _post(settings.universal_soap_url, envelope, _QUERY_ACTION, client)
    root = _parse_xml(raw)
    error_code = _text(root, "Error_spcCode") or _text(root, "ErrorCode")
    error = _text(root, "Error_spcMessage") or _text(root, "ErrorMsg")
    if not _accepted(error_code, error):
        exc = UniversalEmissionError(502, error or "Universal no informó el estado del voucher")
        exc.http_status = status_code
        exc.response_body = {"error_code": error_code, "error": error, "body": raw[:4000]}
        raise exc
    voucher = next((node for node in root.iter() if _local(node.tag) == "Voucher"), None)
    if voucher is None:
        exc = UniversalEmissionError(502, "Universal no informó el estado del voucher")
        exc.http_status = status_code
        exc.response_body = {"body": raw[:4000]}
        raise exc
    payments = [
        UniversalCollectedPayment(
            operation_num=_direct_text(node, "operationNum"),
            status=_direct_text(node, "status"),
            payment_link=_direct_text(node, "paymentLink"),
        )
        for node in voucher.iter()
        if _local(node.tag) == "Payments"
    ]
    return UniversalVoucherState(
        voucher_status=_direct_text(voucher, "voucherStatus"),
        voucher_sub_status=_direct_text(voucher, "voucherSubStatus"),
        payments=payments,
        status_code=status_code,
        response_body={
            "voucher_status": _direct_text(voucher, "voucherStatus"),
            "voucher_sub_status": _direct_text(voucher, "voucherSubStatus"),
            "payments": [item.status for item in payments],
        },
    )


def universal_charge_confirmed(state: UniversalVoucherState) -> bool:
    """El voucher está activo y algún cobro quedó confirmado."""
    if _status_key(state.voucher_status) != "activo":
        return False
    return any(_status_key(item.status) == "confirmado" for item in state.payments)


def universal_link_expired(state: UniversalVoucherState) -> bool:
    """El cobro más nuevo está vencido. Universal los devuelve del más reciente al más viejo."""
    if not state.payments:
        return False
    return _status_key(state.payments[0].status) == "vencido"


def query_universal_voucher_portal(
    *,
    voucher_number: str,
    organization_id: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Completa la emisión. Sin esta consulta Universal no deja listo el PDF."""
    settings = _require_universal_settings()
    if not voucher_number.strip() or not organization_id.strip():
        raise UniversalEmissionError(400, "Falta el voucher de Universal")
    envelope = _portal_envelope(
        username=settings.universal_username,
        password=settings.universal_password,
        voucher_number=voucher_number.strip(),
        organization_id=organization_id.strip(),
    )
    raw, status_code = _post(settings.universal_soap_url, envelope, _PORTAL_ACTION, client)
    root = _parse_xml(raw)
    error_code = _text(root, "Error_spcCode") or _text(root, "ErrorCode")
    error = _text(root, "Error_spcMessage") or _text(root, "ErrorMsg")
    if not _accepted(error_code, error):
        exc = UniversalEmissionError(502, error or "Universal no completó la emisión del voucher")
        exc.http_status = status_code
        exc.response_body = {"error_code": error_code, "error": error, "body": raw[:4000]}
        raise exc
    return {
        "error_code": error_code,
        "error": error,
        "voucher_number": voucher_number.strip(),
        "status_code": status_code,
    }


def retire_universal_lead(lead_id: str, client: httpx.Client | None = None) -> None:
    """Da de baja el lead después de emitir. No deshace el voucher si falla."""
    settings = get_settings()
    envelope = (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:lead="http://siebel.com/marketing/leads">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(settings.universal_username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(settings.universal_password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<lead:LeadServiceRetireLead_Input>"
        "<lead:Comments></lead:Comments>"
        "<lead:ReasonCode>Venta Online</lead:ReasonCode>"
        f"<lead:LeadId>{_xml(lead_id)}</lead:LeadId>"
        "</lead:LeadServiceRetireLead_Input></soapenv:Body></soapenv:Envelope>"
    )
    _post(settings.universal_soap_url, envelope, _BAJA_ACTION, client)


def fetch_universal_voucher_pdf(
    voucher_number: str,
    organization_id: str,
    lang: str = "es",
    client: httpx.Client | None = None,
) -> bytes:
    settings = get_settings()
    language = _LANG.get(lang, "ESN")
    envelope = (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:cus="http://siebel.com/CustomUI"><soapenv:Header>'
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        "<wsse:UsernameToken>"
        f"<wsse:Username>{_xml(settings.universal_username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(settings.universal_password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<cus:SendReportOper>"
        f"<Language>{language}</Language>"
        f"<VoucherNumber>{_xml(voucher_number)}</VoucherNumber>"
        "<Tarifa>N</Tarifa>"
        f"<Organization>{_xml(organization_id)}</Organization>"
        "</cus:SendReportOper></soapenv:Body></soapenv:Envelope>"
    )
    raw, status_code = _post(settings.universal_soap_url, envelope, _PDF_ACTION, client)
    root = _parse_xml(raw)
    encoded = _text(root, "ReportOutputFileBuffer")
    if not encoded:
        exc = UniversalEmissionError(502, "Universal no devolvió el PDF del voucher")
        exc.http_status = status_code
        exc.response_body = {"body": raw[:4000]}
        raise exc
    try:
        return base64.b64decode(encoded, validate=False)
    except ValueError as exc:
        raise UniversalEmissionError(502, "El PDF de Universal no es válido") from exc


def _require_universal_settings():
    settings = get_settings()
    if not settings.universal_username or not settings.universal_password:
        raise UniversalEmissionError(502, "Faltan las credenciales de Universal")
    if not settings.universal_convenio.strip():
        raise UniversalEmissionError(502, "Falta el convenio de Universal")
    return settings


def _accepted(code: str, message: str) -> bool:
    if code.strip() in {"00", "0"}:
        return True
    return message.strip().casefold() in _OK_MESSAGES


def _status_key(value: str) -> str:
    return " ".join(value.split()).casefold()


def _cobro_envelope(
    *,
    username: str,
    password: str,
    convenio: str,
    lead_id: str,
    control_number: str,
    organization_id: str,
    seller_code: str,
    plan_name: str,
    destination: str,
    currency: str,
    amount: Decimal,
    issued_on: date,
    departure_date: date,
    return_date: date,
    passengers: list[UniversalPassengerDraft],
    callback_url: str,
) -> str:
    solicitantes = "".join(_cobro_solicitante(passenger) for passenger in passengers)
    callback = f"<ua:UrlCallback>{_xml(callback_url)}</ua:UrlCallback>" if callback_url else ""
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:cus="http://siebel.com/CustomUI" '
        'xmlns:ua="http://www.siebel.com/xml/UA%20Alta%20Voucher%20Cobro%20Request">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<cus:Alta_Voucher_GestionCobro_Oper_Input><ua:UAAltaVoucherCobroRequest><ua:DatosVoucher>"
        "<ua:PagoOffline>N</ua:PagoOffline>"
        "<ua:PagoCtaCte>N</ua:PagoCtaCte>"
        f"<ua:Vendedor>{_xml(seller_code)}</ua:Vendedor>"
        f"<ua:Precio>{amount}</ua:Precio>"
        "<ua:PostProcesoFlag>Y</ua:PostProcesoFlag>"
        f"<ua:NroControl>{_xml(control_number)}</ua:NroControl>"
        f"<ua:MonedaLista>{_xml(currency)}</ua:MonedaLista>"
        f"<ua:LeadId>{_xml(lead_id)}</ua:LeadId>"
        f"<ua:FechaVigencia>{_soap_date(departure_date)}</ua:FechaVigencia>"
        f"<ua:FechaFinal>{_soap_date(return_date)}</ua:FechaFinal>"
        f"<ua:FechaEmision>{_soap_date(issued_on)}</ua:FechaEmision>"
        "<ua:EnvioVoucherMail>N</ua:EnvioVoucherMail>"
        f"<ua:Destino>{_xml(destination)}</ua:Destino>"
        f"<ua:Contrato>{_xml(convenio)}</ua:Contrato>"
        f"<ua:Canal>{_CHANNEL}</ua:Canal>"
        "<ua:Tarifa>N</ua:Tarifa>"
        f"{solicitantes}"
        "<ua:DatosProducto>"
        f"<ua:NombreProducto>{_xml(plan_name)}</ua:NombreProducto>"
        "</ua:DatosProducto><ua:DatosAgencia>"
        f"<ua:OrganizacionRegistradora>{_xml(organization_id)}</ua:OrganizacionRegistradora>"
        "</ua:DatosAgencia><ua:DatosCobro>"
        f"{callback}"
        "<ua:EnvioLink>N</ua:EnvioLink>"
        "<ua:CobroLink>Y</ua:CobroLink>"
        "</ua:DatosCobro></ua:DatosVoucher></ua:UAAltaVoucherCobroRequest>"
        "</cus:Alta_Voucher_GestionCobro_Oper_Input></soapenv:Body></soapenv:Envelope>"
    )


def _cobro_solicitante(passenger: UniversalPassengerDraft) -> str:
    email = (
        f"<ua:CorreoElectronicoSolicitante>{_xml(passenger.email)}</ua:CorreoElectronicoSolicitante>"
        if passenger.email
        else ""
    )
    return (
        "<ua:DatosSolicitante>"
        f"<ua:TipoDocumentoSolicitante>{_xml(document_type_name(passenger.document_type))}</ua:TipoDocumentoSolicitante>"
        f"<ua:PaisResidenciaSolicitante>{_RESIDENCE}</ua:PaisResidenciaSolicitante>"
        f"<ua:NroDocumentoSolicitante>{_xml(passenger.document_number)}</ua:NroDocumentoSolicitante>"
        f"<ua:NombreSolicitante>{_xml(passenger.first_name)}</ua:NombreSolicitante>"
        f"<ua:FechaNacimientoSolicitante>{_soap_date(passenger.birth_date)}</ua:FechaNacimientoSolicitante>"
        f"{email}"
        f"<ua:ApellidoSolicitante>{_xml(passenger.last_name)}</ua:ApellidoSolicitante>"
        "</ua:DatosSolicitante>"
    )


def _link_envelope(
    *,
    username: str,
    password: str,
    voucher_number: str,
    organization_id: str,
    email: str,
    callback_url: str,
) -> str:
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<SolicitudLinkCobroOper_Input>"
        f"<NroVoucher>{_xml(voucher_number)}</NroVoucher>"
        f"<EmailCobroLink>{_xml(email)}</EmailCobroLink>"
        "<EnvioLink>N</EnvioLink>"
        f"<OrganizacionEmisora>{_xml(organization_id)}</OrganizacionEmisora>"
        f"<UrlCallback>{_xml(callback_url)}</UrlCallback>"
        "</SolicitudLinkCobroOper_Input></soapenv:Body></soapenv:Envelope>"
    )


def _query_envelope(
    *,
    username: str,
    password: str,
    organization_id: str,
    voucher_number: str,
    control_number: str,
) -> str:
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:cus="http://siebel.com/CustomUI">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<cus:queryVoucherLite_Input>"
        f"<cus:organizationId>{_xml(organization_id)}</cus:organizationId>"
        f"<cus:voucherNum>{_xml(voucher_number)}</cus:voucherNum>"
        f"<cus:controlNum>{_xml(control_number)}</cus:controlNum>"
        "</cus:queryVoucherLite_Input></soapenv:Body></soapenv:Envelope>"
    )


def _portal_envelope(
    *,
    username: str,
    password: str,
    voucher_number: str,
    organization_id: str,
) -> str:
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:cus="http://siebel.com/CustomUI">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<cus:QueryVoucherPortalOper_Input>"
        f"<cus:VoucherNumber>{_xml(voucher_number)}</cus:VoucherNumber>"
        f"<cus:Organization>{_xml(organization_id)}</cus:Organization>"
        "</cus:QueryVoucherPortalOper_Input></soapenv:Body></soapenv:Envelope>"
    )


def _alta_envelope(
    *,
    username: str,
    password: str,
    convenio: str,
    lead_id: str,
    control_number: str,
    organization_id: str,
    seller_code: str,
    plan_name: str,
    destination: str,
    currency: str,
    amount: Decimal,
    issued_on: date,
    departure_date: date,
    return_date: date,
    passengers: list[UniversalPassengerDraft],
) -> str:
    solicitantes = "".join(_solicitante(passenger) for passenger in passengers)
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
        'xmlns:cus="http://siebel.com/CustomUI" '
        'xmlns:ua="http://www.siebel.com/xml/UA%20Alta%20Vouche%20Min%20Request">'
        "<soapenv:Header>"
        '<wsse:Security xmlns:wsse="http://schemas.xmlsoap.org/ws/2002/07/secext">'
        '<wsse:UsernameToken xmlns:wsu="http://schemas.xmlsoap.org/ws/2002/07/utility">'
        f"<wsse:Username>{_xml(username)}</wsse:Username>"
        f'<wsse:Password Type="wsse:PasswordText">{_xml(password)}</wsse:Password>'
        "</wsse:UsernameToken></wsse:Security></soapenv:Header><soapenv:Body>"
        "<cus:Alta_Voucher_Operation_Input><ua:UAAltaVoucheMinRequest><ua:DatosVoucher>"
        f"<ua:NroControl>{_xml(control_number)}</ua:NroControl>"
        f"<ua:Vendedor>{_xml(seller_code)}</ua:Vendedor>"
        f"<ua:FechaEmision>{_soap_date(issued_on)}</ua:FechaEmision>"
        f"<ua:Destino>{_xml(destination)}</ua:Destino>"
        f"<ua:FechaVigencia>{_soap_date(departure_date)}</ua:FechaVigencia>"
        f"<ua:FechaFinal>{_soap_date(return_date)}</ua:FechaFinal>"
        f"<ua:MonedaLista>{_xml(currency)}</ua:MonedaLista>"
        f"<ua:Precio>{amount}</ua:Precio>"
        f"<ua:Canal>{_CHANNEL}</ua:Canal>"
        f"<ua:Contrato>{_xml(convenio)}</ua:Contrato>"
        f"<ua:LeadId>{_xml(lead_id)}</ua:LeadId>"
        "<ua:EnvioVoucherMail>N</ua:EnvioVoucherMail>"
        "<ua:PostProcesoFlag>Y</ua:PostProcesoFlag>"
        "<ua:DatosAgencia>"
        f"<ua:OrganizacionRegistradora>{_xml(organization_id)}</ua:OrganizacionRegistradora>"
        "</ua:DatosAgencia><ua:DatosProducto>"
        f"<ua:NombreProducto>{_xml(plan_name)}</ua:NombreProducto>"
        f"</ua:DatosProducto>{solicitantes}"
        "</ua:DatosVoucher></ua:UAAltaVoucheMinRequest>"
        "</cus:Alta_Voucher_Operation_Input></soapenv:Body></soapenv:Envelope>"
    )


def _solicitante(passenger: UniversalPassengerDraft) -> str:
    email = f"<ua:CorreoElectronicoSolicitante>{_xml(passenger.email)}</ua:CorreoElectronicoSolicitante>" if passenger.email else ""
    return (
        "<ua:DatosSolicitante>"
        f"<ua:NombreSolicitante>{_xml(passenger.first_name)}</ua:NombreSolicitante>"
        f"<ua:ApellidoSolicitante>{_xml(passenger.last_name)}</ua:ApellidoSolicitante>"
        f"<ua:TipoDocumentoSolicitante>{_xml(document_type_name(passenger.document_type))}</ua:TipoDocumentoSolicitante>"
        f"<ua:NroDocumentoSolicitante>{_xml(passenger.document_number)}</ua:NroDocumentoSolicitante>"
        f"<ua:PaisResidenciaSolicitante>{_RESIDENCE}</ua:PaisResidenciaSolicitante>"
        f"<ua:FechaNacimientoSolicitante>{_soap_date(passenger.birth_date)}</ua:FechaNacimientoSolicitante>"
        f"{email}</ua:DatosSolicitante>"
    )


def _post(
    url: str,
    envelope: str,
    action: str,
    client: httpx.Client | None,
) -> tuple[str, int]:
    headers = {
        "Content-Type": "text/xml;charset=UTF-8",
        "Accept": "text/xml",
        "SOAPAction": f'"{action}"',
        "User-Agent": "Cotizador-API/1.0",
    }
    own_client = client is None
    http = client or httpx.Client(timeout=_HTTP_TIMEOUT)
    try:
        response = http.post(url, content=envelope.encode("utf-8"), headers=headers)
    except httpx.HTTPError as exc:
        raise UniversalEmissionError(502, "Universal no respondió") from exc
    finally:
        if own_client:
            http.close()
    if response.status_code >= 400:
        exc = UniversalEmissionError(502, "Universal rechazó la solicitud")
        exc.http_status = response.status_code
        exc.response_body = {"body": response.text[:4000]}
        raise exc
    return response.text, response.status_code


def _parse_xml(raw: str) -> ET.Element:
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise UniversalEmissionError(502, "Universal devolvió un XML inválido") from exc


def _text(root: ET.Element, name: str) -> str:
    for node in root.iter():
        if _local(node.tag) == name and (node.text or "").strip():
            return (node.text or "").strip()
    return ""


def _direct_text(node: ET.Element, name: str) -> str:
    for child in list(node):
        if _local(child.tag) == name and (child.text or "").strip():
            return (child.text or "").strip()
    return ""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _soap_date(value: date) -> str:
    return value.strftime("%m/%d/%Y")


def _xml(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
