# Emisión Universal

El panel cotiza como hasta ahora. Cuando el usuario elige un plan de Universal, abre una venta. El cobro es la pasarela de Universal: el alta crea el voucher en pendiente y devuelve un link. La venta queda emitida cuando Universal confirma el pago.

Hay un solo voucher para toda la venta. Cada pasajero viaja dentro de esa emisión.

Los campos de cada respuesta también están en `/docs`.

## Orden

1. `POST /v1/quotes`.
2. `POST /v1/sales`.
3. `POST /v1/sales/{id}/passengers`.
4. `POST /v1/sales/{id}/payment`. La respuesta trae `checkout_url`: es el link de la pasarela de Universal. Hay que abrirlo. Universal no manda ese mail.
5. `POST /v1/sales/{id}/payment/confirm` cuando el pasajero vuelve. Si el pago sigue pendiente, `payment_received` es `false`.
6. Si el link venció, repetir el paso 4. La respuesta trae un link nuevo.
7. `GET /v1/sales/{id}` para retomar. Mientras el pago está pendiente, `checkout_url` sigue disponible. El voucher aparece cuando la venta queda `issued`.

`POST /v1/sales/{id}/payment/simulate` no aplica a Universal y responde 400.

El PDF es `GET /v1/sales/{id}/voucher/pdf?lang=es`. `lang` acepta `es`, `en` o `pt`. Hay que pedirlo con el JWT y abrirlo como blob. Un `window.open` sin header falla.

## Qué cambia respecto de Inter Assist

En la cotización, el plan de Universal trae:

- `id`: lead de esa cotización (`IdLeadOut`). Cambia en cada cotización. Es el `quote_id` de la venta. No volver a cotizar para validarlo.
- `plan_id`: producto (`IdProducto`). Va en `quote.product_id`.
- `plan_name`: nombre comercial, el tag `Producto`. Se muestra en el panel.
- `product_name`: nombre de la lista de Siebel, el tag `NombreProducto`. Hay que reenviarlo al abrir la venta. El alta lo manda como nombre de producto. No usar `plan_name` para eso: si trae la promo, Siebel lo rechaza.
- `final_rate_usd`: precio en dólares. Va en `quote.amount_usd`.
- `final_rate`: precio local cuando Universal lo informa. Va en `quote.amount_local`.

Mandar los precios que se le mostraron al usuario, con markup incluido.

Si el origen no es Argentina, la cotización no trae planes de Universal. No hace falta ocultarlos a mano.

## Abrir venta

```json
{
  "company": "universal",
  "quote_id": "1-LEAD",
  "quote": {
    "departure_date": "2026-06-20",
    "return_date": "2026-06-27",
    "ages": [35],
    "origin": "AR",
    "destination_id": 3,
    "trip_type": "unico_viaje",
    "days_range": null,
    "plan_name": "Master DP 35%OFF (NO INCLUYE 18% IMPUESTO DE LEY)",
    "product_name": "Master",
    "product_id": "PROD-1",
    "amount_usd": "120.50",
    "amount_local": "150000.00",
    "markup": "0"
  }
}
```

- `quote_id` es `id` del plan, no `plan_id`.
- `quote.product_name` es `product_name` del plan. Es el nombre que se emite. `plan_name` queda solo para mostrar.
- No van `amount`, `currency` ni `promocion_id`.
- `amount_usd` es obligatorio.
- `amount_local` es obligatorio si `destination_id` es `1` (Argentina). Esa venta queda en ARS y el precio emitido es `amount_local`. En cualquier otro destino la venta queda en USD y el precio emitido es `amount_usd`.
- `unico_viaje` y `larga_estadia` requieren `return_date`.
- Hasta 10 pasajeros.
- 201 si la venta es nueva (`product_selected`, pago `not_started`). 200 si el mismo usuario ya tenía esa cotización.

## Pasajeros y pago

El body de pasajeros y de pago es el de las otras compañías. El medio de pago que devuelven los pasajeros es `universal` (`Pasarela Universal`). El `payment_method_id` del POST puede ser ese id.

Documentos admitidos: `dni`, `passport`, `cuit`. El CUIT se informa a Universal como Otros.

La dirección y el contacto de emergencia se guardan en nuestra venta. Universal recibe nombre, apellido, documento, nacimiento, email y residencia Argentina.

`POST /v1/sales/{id}/payment` crea el voucher en Universal y deja la venta impaga, en `passengers_complete`, con pago `pending`. `checkout_url` es el link de la pasarela. El pasajero paga ahí. No se cargan datos de tarjeta en esta API.

Si `PUBLIC_API_BASE_URL` está configurada, Universal avisa a `POST /v1/sales/{id}/universal/payment-notification` cuando el pago se confirma. Ese aviso no lleva firma: la API igual consulta el voucher antes de emitirlo. Sin esa URL, el panel se entera al llamar a confirm.

## Confirmar

`POST /v1/sales/{id}/payment/confirm` consulta el voucher en Universal.

- Voucher `Activo` y cobro `Confirmado`: la API completa la emisión con `QueryVoucherPortalOper` y recién entonces deja la venta `issued`. La respuesta trae `payment_received: true`, un `voucher_number` y `voucher_url`.
- El link sigue vigente o está vencido: `payment_received: false`. Para un link vencido, volver a llamar a `POST /v1/sales/{id}/payment`.
- El pago no se inició: 409.

El alta de cobro manda `EnvioVoucherMail` en `N`, `Tarifa` en `N` y `PostProcesoFlag` en `Y`, para que Universal no deje el PDF en un proceso batch.

El PDF responde 409 hasta que la venta está `issued`. Al pedirlo, la API vuelve a consultar `QueryVoucherPortalOper` y después obtiene el archivo con `SendReportOper`.

## Organización de la agencia

El RowId de Siebel y el código de vendedor son uno por agencia. Se cargan en la ficha de la agencia, no en el vendedor de la plataforma. El vendedor de la plataforma usa los de su agencia.

`PUT /v1/agencies/{id}/credentials/universal`

```json
{ "organizacion_emisora": "1-DXFJJOU", "vendedor": "TOMASINLUCIANO" }
```

`organizacion_emisora` va en la cotización y en el alta. `vendedor` va solo en el alta. Si `vendedor` viene vacío, el alta usa `UNIVERSAL_VENDEDOR`. El código de la agencia queda congelado en la venta al abrirla; el del entorno se resuelve al crear el voucher. Si la agencia no tiene credencial, la cotización y la emisión usan `UNIVERSAL_ORGANIZACION_EMISORA` y `UNIVERSAL_VENDEDOR`. Usuario y convenio siguen siendo los del servidor. `GET` y `DELETE` son los mismos de las credenciales de agencia.

## Estados

Emisión: `product_selected`, `passengers_complete`, `emitting`, `issued`, `emission_failed`, `cancelled`.

Pago: `not_started`, `pending`, `approved`, `rejected`.
