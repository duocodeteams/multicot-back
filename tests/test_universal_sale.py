"""Venta Universal: cobro simulado y alta SOAP mockeada."""

from datetime import date
from decimal import Decimal
from xml.etree import ElementTree as ET
from unittest import TestCase
from unittest.mock import patch

from cryptography.fernet import Fernet

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

import app.models  # noqa: F401
from app.core.config import settings
from app.credentials.service import (
    resolve_universal_organization,
    resolve_universal_seller,
    upsert_agency_credential,
)
from app.models.agency import Agency, BillingFrequency, PaymentMethod, TaxCondition
from app.models.company import Company
from app.models.sale import EmissionStatus, Sale, SalePaymentStatus, Voucher
from app.models.seller import Seller
from app.models.user import User, UserRole
from app.quotations.schemas import QuoteRequest
from app.sales.schemas import (
    PassengersCreate,
    PaymentStart,
    UniversalQuoteSnapshot,
)
from app.sales.service import (
    SaleFlowError,
    confirm_universal_payment,
    confirm_universal_payment_from_notification,
    get_sale_for_user,
    open_universal_sale,
    set_universal_passengers,
    start_universal_payment,
)
from app.services.companies.universal import UniversalQuoteProvider, universal_coverage_end
from app.services.companies.universal_emission import (
    UniversalCharge,
    UniversalCollectedPayment,
    UniversalEmissionError,
    UniversalPassengerDraft,
    UniversalVoucherState,
    _alta_envelope,
    _cobro_envelope,
    _portal_envelope,
    document_type_name,
    open_universal_charge,
    query_universal_voucher_portal,
    universal_charge,
    universal_charge_confirmed,
    universal_link_expired,
)

ORG = "1-SELLER-ORG"


def _quote(**overrides) -> UniversalQuoteSnapshot:
    data = dict(
        departure_date=date(2026, 6, 20),
        return_date=date(2026, 6, 27),
        ages=[35],
        origin="AR",
        destination_id=3,
        trip_type="unico_viaje",
        plan_name="Master DP 35%OFF (NO INCLUYE 18% IMPUESTO DE LEY)",
        product_name="Master",
        product_id="PROD-1",
        amount_usd=Decimal("120.50"),
        amount_local=Decimal("150000.00"),
        markup=Decimal("0"),
    )
    data.update(overrides)
    return UniversalQuoteSnapshot(**data)


def _passengers(*, document_type: str = "dni") -> PassengersCreate:
    return PassengersCreate.model_validate(
        {
            "emergency_contact": {
                "first_name": "Luis",
                "last_name": "Perez",
                "phone": "+5491100000001",
            },
            "passengers": [
                {
                    "is_holder": True,
                    "first_name": "Maria",
                    "last_name": "Garcia",
                    "birth_date": "1991-03-15",
                    "document_type": document_type,
                    "document_number": "30123456",
                    "email": "maria.garcia@example.com",
                    "phone": "1144556677",
                    "country_id": "AR",
                    "province_id": "BA",
                    "street": "Av. Ejemplo",
                    "street_number": "123",
                    "city": "Buenos Aires",
                }
            ],
        }
    )


def _payment_start() -> PaymentStart:
    return PaymentStart(
        payment_method_id="universal",
        return_url_ok="https://panel.example/ok",
        return_url_error="https://panel.example/error",
        return_url_pending="https://panel.example/pendiente",
    )


def _charge() -> UniversalCharge:
    return UniversalCharge(
        number="T417700001",
        payment_link="https://pay.example/universal",
        voucher_status="Pendiente",
        status_code=200,
        request_body={"lead_id": "LEAD-1"},
        response_body={"voucher_number": "T417700001"},
    )


def _pending_state() -> UniversalVoucherState:
    return UniversalVoucherState(
        voucher_status="Pendiente",
        voucher_sub_status="Pendiente de Cobro",
        payments=[UniversalCollectedPayment("1", "Enviado", "https://pay.example/universal")],
        status_code=200,
        response_body={"voucher_status": "Pendiente"},
    )


def _paid_state() -> UniversalVoucherState:
    return UniversalVoucherState(
        voucher_status="Activo",
        voucher_sub_status="Activo",
        payments=[UniversalCollectedPayment("2", "Confirmado", "https://pay.example/universal")],
        status_code=200,
        response_body={"voucher_status": "Activo"},
    )


def _expired_state() -> UniversalVoucherState:
    return UniversalVoucherState(
        voucher_status="Pendiente",
        voucher_sub_status="Pendiente de Cobro",
        payments=[UniversalCollectedPayment("3", "Vencido", "https://pay.example/old")],
        status_code=200,
        response_body={"voucher_status": "Pendiente"},
    )


class UniversalChargeTest(TestCase):
    def test_national_charges_pesos_and_abroad_charges_dollars(self) -> None:
        currency, amount, destination = universal_charge(1, Decimal("10"), Decimal("9000"))
        self.assertEqual((currency, amount, destination), ("ARS", Decimal("9000"), "Territorio Nacional"))

        currency, amount, destination = universal_charge(3, Decimal("120.50"), Decimal("9000"))
        self.assertEqual((currency, amount, destination), ("USD", Decimal("120.50"), "Europa"))

    def test_national_without_local_price_is_rejected(self) -> None:
        with self.assertRaises(Exception) as raised:
            universal_charge(1, Decimal("10"), None)
        self.assertEqual(raised.exception.status_code, 400)

    def test_cuit_is_otros_and_the_alta_uses_turismo(self) -> None:
        self.assertEqual(document_type_name("cuit"), "Otros")
        self.assertEqual(document_type_name("passport"), "Pasaporte")
        envelope = _alta_envelope(
            username="WSPRUEBAAR",
            password="secret",
            convenio="1-CONVENIO",
            lead_id="LEAD-1",
            control_number="DYS-UA-1",
            organization_id=ORG,
            seller_code="WSPRUEBAAR",
            plan_name="UNIVERSAL 100",
            destination="Territorio Nacional",
            currency="ARS",
            amount=Decimal("9000"),
            issued_on=date(2026, 11, 16),
            departure_date=date(2026, 6, 20),
            return_date=date(2026, 6, 27),
            passengers=[
                UniversalPassengerDraft(
                    first_name="Maria",
                    last_name="Garcia",
                    birth_date=date(1991, 3, 15),
                    document_type="cuit",
                    document_number="20111222333",
                    email="maria@test.com",
                )
            ],
        )
        self.assertIn("<ua:Canal>Turismo</ua:Canal>", envelope)
        self.assertIn("<ua:MonedaLista>ARS</ua:MonedaLista>", envelope)
        self.assertIn("<ua:TipoDocumentoSolicitante>Otros</ua:TipoDocumentoSolicitante>", envelope)
        self.assertIn("<ua:PaisResidenciaSolicitante>ARGENTINA</ua:PaisResidenciaSolicitante>", envelope)
        self.assertIn(f"<ua:OrganizacionRegistradora>{ORG}</ua:OrganizacionRegistradora>", envelope)
        self.assertIn("<ua:Vendedor>WSPRUEBAAR</ua:Vendedor>", envelope)
        self.assertNotIn("secret", envelope.split("Password")[0])
        differentiated = _alta_envelope(
            username="WSPRUEBAAR",
            password="secret",
            convenio="1-CONVENIO",
            lead_id="LEAD-1",
            control_number="DYS-UA-1",
            organization_id="1-DXFJJOU",
            seller_code="TOMASINLUCIANO",
            plan_name="UNIVERSAL 100",
            destination="Europa",
            currency="USD",
            amount=Decimal("120.50"),
            issued_on=date(2026, 11, 16),
            departure_date=date(2026, 6, 20),
            return_date=date(2026, 6, 27),
            passengers=[],
        )
        self.assertIn("<wsse:Username>WSPRUEBAAR</wsse:Username>", differentiated)
        self.assertIn("<ua:Vendedor>TOMASINLUCIANO</ua:Vendedor>", differentiated)
        self.assertIn("<ua:OrganizacionRegistradora>1-DXFJJOU</ua:OrganizacionRegistradora>", differentiated)

    def test_charge_link_uses_the_seller_code_and_does_not_email_it(self) -> None:
        envelope = _cobro_envelope(
            username="WSPRUEBAAR",
            password="secret",
            convenio="1-CONVENIO",
            lead_id="LEAD-1",
            control_number="DYS-UA-1",
            organization_id="1-DXFJJOU",
            seller_code="TOMASINLUCIANO",
            plan_name="Master",
            destination="Europa",
            currency="USD",
            amount=Decimal("120.50"),
            issued_on=date(2026, 11, 16),
            departure_date=date(2026, 6, 20),
            return_date=date(2026, 6, 27),
            passengers=[
                UniversalPassengerDraft(
                    first_name="Maria",
                    last_name="Garcia",
                    birth_date=date(1991, 3, 15),
                    document_type="dni",
                    document_number="30123456",
                    email="maria@test.com",
                )
            ],
            callback_url="https://api.ejemplo.com/v1/sales/1/universal/payment-notification",
        )
        self.assertIn("<wsse:Username>WSPRUEBAAR</wsse:Username>", envelope)
        self.assertIn("<ua:Vendedor>TOMASINLUCIANO</ua:Vendedor>", envelope)
        self.assertIn("<ua:CobroLink>Y</ua:CobroLink>", envelope)
        self.assertIn("<ua:EnvioLink>N</ua:EnvioLink>", envelope)
        self.assertIn("<ua:PostProcesoFlag>Y</ua:PostProcesoFlag>", envelope)
        self.assertIn("<ua:Tarifa>N</ua:Tarifa>", envelope)
        self.assertIn("<ua:EnvioVoucherMail>N</ua:EnvioVoucherMail>", envelope)
        self.assertIn("https://api.ejemplo.com/v1/sales/1/universal/payment-notification", envelope)
        self.assertNotIn("EmailCobroLink", envelope)

    def test_portal_query_asks_for_the_voucher_and_the_organization(self) -> None:
        envelope = _portal_envelope(
            username="WSPRUEBAAR",
            password="secret",
            voucher_number="T417700001",
            organization_id=ORG,
        )
        self.assertIn("<cus:QueryVoucherPortalOper_Input>", envelope)
        self.assertIn("<cus:VoucherNumber>T417700001</cus:VoucherNumber>", envelope)
        self.assertIn(f"<cus:Organization>{ORG}</cus:Organization>", envelope)
        self.assertIn("<wsse:Username>WSPRUEBAAR</wsse:Username>", envelope)

    def test_portal_query_rejects_a_failed_response(self) -> None:
        previous = (
            settings.universal_username,
            settings.universal_password,
            settings.universal_convenio,
        )
        settings.universal_username = "WSPRUEBAAR"
        settings.universal_password = "secret"
        settings.universal_convenio = "1-CONVENIO"
        try:
            with patch(
                "app.services.companies.universal_emission._post",
                return_value=(
                    "<x><Error_spcCode>01</Error_spcCode>"
                    "<Error_spcMessage>Voucher no procesado</Error_spcMessage></x>",
                    200,
                ),
            ):
                with self.assertRaises(UniversalEmissionError) as raised:
                    query_universal_voucher_portal(
                        voucher_number="T417700001",
                        organization_id=ORG,
                    )
            self.assertEqual(raised.exception.detail, "Voucher no procesado")
        finally:
            (
                settings.universal_username,
                settings.universal_password,
                settings.universal_convenio,
            ) = previous

    def test_missing_seller_code_uses_the_env_default(self) -> None:
        previous = (
            settings.universal_username,
            settings.universal_password,
            settings.universal_convenio,
            settings.universal_vendedor,
        )
        settings.universal_username = "WSBIANTAR"
        settings.universal_password = "secret"
        settings.universal_convenio = "1-CONVENIO"
        settings.universal_vendedor = "VENDEDOR-DEFAULT"
        captured: dict[str, str] = {}

        def fake_post(_url, envelope, _action, client=None):
            captured["envelope"] = envelope
            return (
                "<x><ErrorCode>00</ErrorCode><ErrorMsg>OK</ErrorMsg>"
                "<NroVoucher>T1</NroVoucher><LinkCobro>https://pay.example</LinkCobro></x>",
                200,
            )

        try:
            with patch("app.services.companies.universal_emission._post", side_effect=fake_post):
                open_universal_charge(
                    lead_id="LEAD-1",
                    control_number="DYS-UA-1",
                    organization_id=ORG,
                    plan_name="Master",
                    destination="Europa",
                    currency="USD",
                    amount=Decimal("120.50"),
                    departure_date=date(2026, 6, 20),
                    return_date=date(2026, 6, 27),
                    trip_type="unico_viaje",
                    passengers=[],
                    seller_code="",
                )
            self.assertIn("<ua:Vendedor>VENDEDOR-DEFAULT</ua:Vendedor>", captured["envelope"])
            self.assertIn("<wsse:Username>WSBIANTAR</wsse:Username>", captured["envelope"])
            self.assertNotIn("<ua:Vendedor>WSBIANTAR</ua:Vendedor>", captured["envelope"])
        finally:
            (
                settings.universal_username,
                settings.universal_password,
                settings.universal_convenio,
                settings.universal_vendedor,
            ) = previous
        pending = UniversalVoucherState(
            voucher_status="Pendiente",
            voucher_sub_status="Pendiente de Cobro",
            payments=[UniversalCollectedPayment("1", "Enviado", "https://pay.example/1")],
            status_code=200,
            response_body={},
        )
        paid = UniversalVoucherState(
            voucher_status="Activo",
            voucher_sub_status="Activo",
            payments=[UniversalCollectedPayment("2", "Confirmado", "https://pay.example/2")],
            status_code=200,
            response_body={},
        )
        active_without_payment = UniversalVoucherState(
            voucher_status="Activo",
            voucher_sub_status="Activo",
            payments=[],
            status_code=200,
            response_body={},
        )
        expired = UniversalVoucherState(
            voucher_status="Pendiente",
            voucher_sub_status="Pendiente de Cobro",
            payments=[UniversalCollectedPayment("3", "Vencido", "https://pay.example/3")],
            status_code=200,
            response_body={},
        )
        self.assertFalse(universal_charge_confirmed(pending))
        self.assertTrue(universal_charge_confirmed(paid))
        self.assertFalse(universal_charge_confirmed(active_without_payment))
        self.assertTrue(universal_link_expired(expired))
        self.assertFalse(universal_link_expired(pending))

    def test_multiviaje_ends_the_day_before_the_anniversary(self) -> None:
        self.assertEqual(
            universal_coverage_end("multiviaje", date(2026, 3, 1), date(2026, 3, 10)),
            date(2027, 2, 28),
        )
        self.assertEqual(
            universal_coverage_end("unico_viaje", date(2026, 6, 20), date(2026, 6, 27)),
            date(2026, 6, 27),
        )
        self.assertEqual(
            universal_coverage_end("multiviaje", date(2024, 2, 29), date(2024, 3, 10)),
            date(2025, 2, 28),
        )


class UniversalQuoteOrganizationTest(TestCase):
    def test_non_argentina_origin_does_not_call_universal(self) -> None:
        provider = UniversalQuoteProvider()
        settings = provider._settings
        previous = (
            settings.universal_username,
            settings.universal_password,
            settings.universal_organizacion_emisora,
        )
        settings.universal_username = "user"
        settings.universal_password = "pass"
        settings.universal_organizacion_emisora = "1-QA"
        request = QuoteRequest(
            departure_date=date(2026, 6, 20),
            return_date=date(2026, 6, 27),
            ages=[35],
            origin="BR",
            destination_id=3,
            trip_type="unico_viaje",
        )
        try:
            with patch("app.services.companies.universal.httpx.Client") as client:
                plans = provider.get_quotes(request, organization_id="1-QA")
            client.assert_not_called()
            self.assertEqual(plans, [])
        finally:
            (
                settings.universal_username,
                settings.universal_password,
                settings.universal_organizacion_emisora,
            ) = previous

    def test_quote_envelope_uses_the_seller_organization(self) -> None:
        provider = UniversalQuoteProvider()
        request = QuoteRequest(
            departure_date=date(2026, 6, 20),
            return_date=date(2026, 6, 27),
            ages=[35],
            origin="AR",
            destination_id=3,
            trip_type="unico_viaje",
        )
        envelope = provider._build_envelope(request, "Europa", "Un viaje", ORG)
        self.assertIn(f"<ual:OrganizacionEmisora>{ORG}</ual:OrganizacionEmisora>", envelope)

    def test_quote_separates_the_commercial_name_from_the_picklist_name(self) -> None:
        datos = ET.fromstring(
            """
            <DatosLeadCotizadorOut>
              <IdLeadOut>1-LEAD</IdLeadOut>
              <IdProducto>1-PROD</IdProducto>
              <Producto>Master DP 35%OFF (NO INCLUYE 18% IMPUESTO DE LEY)</Producto>
              <NombreProducto>Master</NombreProducto>
              <PrecioEmision>121.30</PrecioEmision>
            </DatosLeadCotizadorOut>
            """
        )
        plan = UniversalQuoteProvider()._datos_to_plan(datos)
        self.assertEqual(plan.id, "1-LEAD")
        self.assertEqual(plan.plan_id, "1-PROD")
        self.assertEqual(plan.plan_name, "Master DP 35%OFF (NO INCLUYE 18% IMPUESTO DE LEY)")
        self.assertEqual(plan.product_name, "Master")


class UniversalSaleFlowTest(TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.company = Company(slug="universal", name="Universal", active=True)
        self.session.add(self.company)
        self.session.commit()
        self.session.refresh(self.company)
        self.owner = self._user("vendedor@test.com", UserRole.SELLER)
        self.other = self._user("otro@test.com", UserRole.SELLER)
        self.session.add(
            Seller(
                user_id=self.owner.id,
                first_name="Betiana",
                last_name="Uzal",
                address="Calle 1",
                nationality="AR",
                birth_date=date(1990, 1, 1),
                comments="",
                commission=Decimal("0"),
            )
        )
        self.session.commit()
        self._previous_org = settings.universal_organizacion_emisora
        self._previous_key = settings.password_encryption_key
        settings.universal_organizacion_emisora = ORG
        settings.password_encryption_key = Fernet.generate_key().decode()

    def tearDown(self) -> None:
        settings.universal_organizacion_emisora = self._previous_org
        settings.password_encryption_key = self._previous_key
        self.session.close()

    def test_seller_organization_is_frozen_on_the_sale(self) -> None:
        self.assertEqual(resolve_universal_organization(self.session, self.owner), ORG)
        sale, created = open_universal_sale(
            self.session,
            self.owner,
            "universal",
            "LEAD-9",
            _quote(),
        )
        self.assertTrue(created)
        self.assertEqual(sale.currency, "USD")
        self.assertEqual(sale.amount, Decimal("120.50"))
        self.assertEqual(sale.provider_context["organization_id"], ORG)
        self.assertEqual(sale.provider_context["seller_code"], "")
        self.assertEqual(resolve_universal_seller(self.session, self.owner), "")
        self.assertEqual(sale.provider_reference, "universal:LEAD-9")

    def test_agency_organization_replaces_the_server_one(self) -> None:
        agency = Agency(
            name="Norte",
            legal_name="Norte SA",
            tax_id="30111222333",
            address="Calle 1",
            country="AR",
            legal_representative_name="Ana",
            agency_email="norte@test.com",
            office_phone="111",
            activation_date=date(2026, 1, 1),
            billing_frequency=BillingFrequency.MONTHLY,
            payment_method=PaymentMethod.TRANSFER,
            tax_condition=TaxCondition.RESPONSABLE_INSCRIPTO,
        )
        self.session.add(agency)
        self.session.commit()
        self.session.refresh(agency)
        seller = self.session.exec(select(Seller).where(Seller.user_id == self.owner.id)).one()
        seller.agency_id = agency.id
        self.session.add(seller)
        self.session.commit()
        upsert_agency_credential(
            self.session,
            agency.id,
            "universal",
            {"organizacion_emisora": "1-AGENCIA", "vendedor": "TOMASINLUCIANO"},
        )

        sale, _created = open_universal_sale(
            self.session,
            self.owner,
            "universal",
            "LEAD-AGENCIA",
            _quote(),
        )

        self.assertEqual(resolve_universal_organization(self.session, self.owner), "1-AGENCIA")
        self.assertEqual(resolve_universal_seller(self.session, self.owner), "TOMASINLUCIANO")
        self.assertEqual(sale.provider_context["organization_id"], "1-AGENCIA")
        self.assertEqual(sale.provider_context["seller_code"], "TOMASINLUCIANO")
        set_universal_passengers(self.session, self.owner, sale.id, _passengers())
        with (
            patch("app.sales.service.open_universal_charge", return_value=_charge()) as opened,
            patch("app.sales.service.retire_universal_lead"),
        ):
            start_universal_payment(self.session, self.owner, sale.id, _payment_start())
        self.assertEqual(opened.call_args.kwargs["organization_id"], "1-AGENCIA")
        self.assertEqual(opened.call_args.kwargs["seller_code"], "TOMASINLUCIANO")

    def test_origin_outside_argentina_is_rejected(self) -> None:
        with self.assertRaises(SaleFlowError) as raised:
            open_universal_sale(
                self.session,
                self.owner,
                "universal",
                "LEAD-9",
                _quote(origin="BR"),
            )
        self.assertEqual(raised.exception.status_code, 400)

    def test_payment_link_waits_until_universal_confirms(self) -> None:
        sale, _created = open_universal_sale(
            self.session,
            self.owner,
            "universal",
            "LEAD-1",
            _quote(destination_id=1),
        )
        self.assertEqual(sale.currency, "ARS")
        self.assertEqual(sale.amount, Decimal("150000.00"))
        passengers = set_universal_passengers(
            self.session, self.owner, sale.id, _passengers(document_type="cuit")
        )
        self.assertEqual(passengers.payment_methods[0].id, "universal")
        self.assertEqual(passengers.payment_methods[0].name, "Pasarela Universal")
        with (
            patch("app.sales.service.open_universal_charge", return_value=_charge()) as opened,
            patch("app.sales.service.retire_universal_lead") as retire,
        ):
            started = start_universal_payment(self.session, self.owner, sale.id, _payment_start())

        opened.assert_called_once()
        kwargs = opened.call_args.kwargs
        self.assertEqual(kwargs["organization_id"], ORG)
        self.assertEqual(kwargs["seller_code"], "")
        self.assertEqual(kwargs["plan_name"], "Master")
        self.assertEqual(kwargs["currency"], "ARS")
        self.assertEqual(kwargs["destination"], "Territorio Nacional")
        self.assertEqual(kwargs["passengers"][0].document_type, "cuit")
        base = settings.public_api_base_url.strip().rstrip("/")
        expected_callback = (
            f"{base}/v1/sales/{sale.id}/universal/payment-notification"
            if base.lower().startswith(("https://", "http://"))
            else ""
        )
        self.assertEqual(kwargs["callback_url"], expected_callback)
        retire.assert_called_once_with("LEAD-1")
        self.assertEqual(started.checkout_url, "https://pay.example/universal")
        self.assertEqual(started.payment_status, SalePaymentStatus.PENDING.value)
        self.assertEqual(started.emission_status, EmissionStatus.PASSENGERS_COMPLETE.value)
        stored_sale = self.session.get(Sale, sale.id)
        self.assertEqual(stored_sale.provider_context["voucher_number"], "T417700001")
        self.assertEqual(
            self.session.exec(select(Voucher).where(Voucher.sale_id == sale.id)).all(),
            [],
        )

        with (
            patch("app.sales.service.fetch_universal_voucher_state", return_value=_pending_state()),
            patch("app.sales.service.query_universal_voucher_portal") as portal,
        ):
            waiting = confirm_universal_payment(self.session, self.owner, sale.id)
        portal.assert_not_called()
        self.assertFalse(waiting.payment_received)
        self.assertIsNone(waiting.voucher_number)

        with (
            patch("app.sales.service.fetch_universal_voucher_state", return_value=_paid_state()),
            patch(
                "app.sales.service.query_universal_voucher_portal",
                return_value={"error_code": "00", "error": "Success", "status_code": 200},
            ) as portal,
        ):
            confirmed = confirm_universal_payment(self.session, self.owner, sale.id)
        portal.assert_called_once_with(voucher_number="T417700001", organization_id=ORG)
        self.assertTrue(confirmed.payment_received)
        self.assertEqual(confirmed.voucher_number, "T417700001")
        stored = self.session.exec(select(Voucher).where(Voucher.sale_id == sale.id)).all()
        self.assertEqual(len(stored), 1)
        self.assertEqual(
            self.session.get(Sale, sale.id).emission_status,
            EmissionStatus.ISSUED.value,
        )

    def test_expired_link_is_replaced(self) -> None:
        sale, _created = open_universal_sale(
            self.session, self.owner, "universal", "LEAD-LINK", _quote()
        )
        set_universal_passengers(self.session, self.owner, sale.id, _passengers())
        with (
            patch("app.sales.service.open_universal_charge", return_value=_charge()),
            patch("app.sales.service.retire_universal_lead"),
        ):
            start_universal_payment(self.session, self.owner, sale.id, _payment_start())
        with (
            patch("app.sales.service.fetch_universal_voucher_state", return_value=_expired_state()),
            patch(
                "app.sales.service.refresh_universal_charge_link",
                return_value="https://pay.example/new",
            ) as refreshed,
        ):
            restarted = start_universal_payment(self.session, self.owner, sale.id, _payment_start())
        refreshed.assert_called_once()
        self.assertEqual(restarted.checkout_url, "https://pay.example/new")
        self.assertFalse(restarted.created)

    def test_notification_checks_the_control_and_confirms_the_voucher(self) -> None:
        sale, _created = open_universal_sale(
            self.session, self.owner, "universal", "LEAD-HOOK", _quote()
        )
        set_universal_passengers(self.session, self.owner, sale.id, _passengers())
        with (
            patch("app.sales.service.open_universal_charge", return_value=_charge()),
            patch("app.sales.service.retire_universal_lead"),
        ):
            start_universal_payment(self.session, self.owner, sale.id, _payment_start())
        with self.assertRaises(SaleFlowError) as raised:
            confirm_universal_payment_from_notification(
                self.session,
                sale.id,
                {"NroControl": "OTRO", "NroVoucher": "T417700001"},
            )
        self.assertEqual(raised.exception.status_code, 409)
        with (
            patch("app.sales.service.fetch_universal_voucher_state", return_value=_paid_state()),
            patch(
                "app.sales.service.query_universal_voucher_portal",
                return_value={"error_code": "00", "error": "Success", "status_code": 200},
            ) as portal,
        ):
            confirmed = confirm_universal_payment_from_notification(
                self.session,
                sale.id,
                {"NroControl": f"DYS-UA-{sale.id}", "NroVoucher": "T417700001", "EstadoVoucher": "Activo"},
            )
        portal.assert_called_once()
        self.assertTrue(confirmed.payment_received)
        self.assertEqual(confirmed.voucher_number, "T417700001")

    def test_another_user_cannot_confirm(self) -> None:
        sale, _created = open_universal_sale(
            self.session,
            self.owner,
            "universal",
            "LEAD-2",
            _quote(),
        )
        with self.assertRaises(SaleFlowError) as raised:
            confirm_universal_payment(self.session, self.other, sale.id)
        self.assertEqual(raised.exception.status_code, 403)

    def test_detail_is_available_for_universal(self) -> None:
        sale, _created = open_universal_sale(
            self.session,
            self.owner,
            "universal",
            "LEAD-3",
            _quote(),
        )
        detail = get_sale_for_user(self.session, self.owner, sale.id)
        self.assertEqual(detail.company, "universal")
        self.assertEqual(detail.emission_status, EmissionStatus.PRODUCT_SELECTED.value)
        self.assertEqual(detail.payment_status, SalePaymentStatus.NOT_STARTED.value)

    def _user(self, email: str, role: UserRole) -> User:
        user = User(email=email, password_hash="x", role=role, active=True)
        self.session.add(user)
        self.session.commit()
        self.session.refresh(user)
        return user
