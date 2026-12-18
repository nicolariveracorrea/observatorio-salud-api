"""Pruebas del conector SENAMHI (Fase 2A), sin red real.

Los HTML/JS/JSON de los fixtures son **sintéticos** y están claramente
etiquetados: reproducen la estructura observada en los iframes públicos de
SENAMHI el 2026-12-18 (tablas, Highcharts, variables JS de ``map_data_ca.php``,
etiqueta ``ddmmaaaahh`` y endpoints JSON), pero no contienen payloads reales ni
hacen peticiones de red.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import zlib
from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import senamhi as senamhi_module
from app.config import Settings
from app.db import db, init_db, now_iso
from app.main import create_app
from app.senamhi import (
    AIR_DAILY_URL,
    AIR_MAP_URL,
    MET_HOURLY_URL,
    TEMP_PAGE_URL,
    TEMP_POINTS_URL,
    SenamhiBusyError,
    SenamhiManager,
    SenamhiSync,
    _JSLiteralParser,
    _apply_payload,
    _official_url,
    finish_senamhi_run,
    latest_senamhi_run,
    list_monthly,
    list_observations,
    parse_air_daily_chart,
    parse_air_map,
    parse_highcharts_chart,
    parse_met_hourly_chart,
    parse_temperature_label,
    parse_temperature_points,
    recompute_monthly,
    request_with_retries,
)

ADMIN_EMAIL = "admin@test.local"
ADMIN_PASSWORD = "admin12345"


def make_settings(tmp_path: Path, **overrides) -> Settings:
    values = {
        "env": "test",
        "data_dir": tmp_path / "data",
        "admin_email": ADMIN_EMAIL,
        "admin_password": ADMIN_PASSWORD,
        "admin_name": "Admin de prueba",
        "bot_enabled": False,
        "bot_autorun": False,
        "model_autotrain": False,
        "model_evidence": False,
        "evidence_autorun": False,
        "senamhi_autorun": False,
        "senamhi_initial_delay_seconds": 0.01,
        "senamhi_request_interval_ms": 0,
        "senamhi_timeout_seconds": 5,
    }
    values.update(overrides)
    return Settings(**values)


def login(client: TestClient, email: str, password: str = ADMIN_PASSWORD):
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


# ---------------------------------------------------- fixtures SINTÉTICOS
def synthetic_temp_label_html() -> str:
    return (
        "<html><body><script>"
        "var startZoom = 6;\n"
        "var ddmmaaaahh = 'Viernes 18 de Diciembre (Entre las 10 y 11 h.)';\n"
        "</script></body></html>"
    )


def synthetic_temp_points_payload() -> list[dict]:
    return [
        {
            "nomb_esta": "ESTACION SINTETICA LIMA",
            "dlat_esta": "-12.04637",
            "dlon_esta": "-77.04279",
            "temp_esta": 21.4,
            "lluv_esta": None,
            "dep": "LIMA",
            "prov": "LIMA",
            "dis": "LIMA",
            "coddpto": "15",
            "alti_esta": 154,
        },
        {
            "nomb_esta": "ESTACION SINTETICA CUSCO",
            "dlat_esta": "-13.53195",
            "dlon_esta": "-71.96746",
            "temp_esta": 12.5,
            "lluv_esta": 0.0,
            "dep": "CUSCO",
            "prov": "CUSCO",
            "dis": "CUSCO",
            "coddpto": "08",
            "alti_esta": 3399,
        },
        {
            "nomb_esta": "ESTACION SINTETICA SIN DEPT",
            "dlat_esta": "-5.0",
            "dlon_esta": "-75.0",
            "temp_esta": 27.0,
            "lluv_esta": None,
            "dep": "PROVINCIA FICTICIA",
            "prov": "X",
            "dis": "Y",
            "coddpto": "99",
            "alti_esta": 120,
        },
    ]


def synthetic_air_map_html() -> str:
    popup = (
        '<table class="cab">'
        '<tr><td><b>Estaci&oacute;n:</b></td><td colspan="3">SAN BORJA SINTETICA</td></tr>'
        '<tr><td><b>Direcci&oacute;n:</b></td><td colspan="3">Dirección pública de prueba</td></tr>'
        '<tr><td><b>Coordenadas:</b></td><td colspan="3">Lat.: 12°6\'31.94" S '
        'Long.: 77°0\'27.68" W - Alt.: 128 msnm.</td></tr>'
        "</table>"
        "<table><tr><td>PROVINCIA</td><td>LIMA</td></tr>"
        "<tr><td>DISTRITO</td><td>SAN BORJA</td></tr>"
        "<tr><td>RECEPCIÓN DE DATOS</td><td>En Línea</td></tr></table>"
        "<table>"
        "<tr><th>Fecha</th><th>Hora</th><th>PM 2,5 µg / m 3</th>"
        "<th>PM 10 µg / m 3</th><th>SO 2 µg / m 3</th><th>NO 2 µg / m 3</th>"
        "<th>O 3 µg / m 3</th><th>CO µg / m 3</th></tr>"
        "<tr><td>18/12/2026</td><td>11:00</td><td>36.75</td><td>82.55</td>"
        "<td>8.33</td><td>30.79</td><td>43.61</td><td>1,644.50</td></tr>"
        "<tr><td>18/12/2026</td><td>10:00</td><td></td><td>96.93</td>"
        "<td>9.12</td><td>39.16</td><td>21.91</td><td>1,311.00</td></tr>"
        "<tr><td>18/12/2026</td><td>09:00</td><td>-999</td><td>88.75</td>"
        "<td>10.53</td><td>36.40</td><td>9.51</td><td>1,173.00</td></tr>"
        "</table>"
        "<div><strong>Informaci&oacute;n SENAMHI - Datos no validados</strong></div>"
        '<iframe src="map_esta.php?estacion=00112270"></iframe>'
    )
    locations = [
        [
            "SAN BORJA SINTETICA [PM25 = 36.75 µg/m³]",
            -12.10859,
            -77.00769,
            "02",
            popup,
            62,
        ]
    ]
    return (
        "<!DOCTYPE html><html><body><script>"
        "var startZoom = 11;\n"
        f"var locations = {json.dumps(locations, ensure_ascii=False)};\n"
        "</script></body></html>"
    )


def synthetic_daily_chart_html(
    *,
    values: str = "12.5,null,-999,14.0",
    categories: str = "'01/12/2026','02/12/2026','03/12/2026','04/12/2026'",
    title: str = r"ESTACI\u00D3N: SAN BORJA () - Lima Centro",
    yaxis: str = r"Material Particulado (PM2.5) (\u00B5g/m3)",
) -> str:
    return f"""<!DOCTYPE HTML><html><body>
<script src="code/highcharts.js"></script>
<script type="text/javascript">
    Highcharts.chart('container', {{
        chart: {{ type: 'line' }},
        title: {{ text: '{title}' }},
        subtitle: {{ text: '' }},
        xAxis: {{ categories: [{categories}], }},
        yAxis: {{ title: {{ text: '{yaxis}' }} }},
        plotOptions: {{ line: {{ dataLabels: {{ enabled: false }} }} }},
        series: [
            /* {{
            name: 'ECA',
            data: []
            }}, */ {{
            name: 'ECA (PM2.5)',
            marker: {{ radius: 0, }},
            color: 'rgba(247,10,08, .9)',
            data: [50,50,50,50,]
        }}, {{
            name: 'Material Particulado menor a 2.5 micras (PM2.5)',
            marker: {{ radius: 0, }},
            data: [{values},]
        }}]
    }});
</script></body></html>"""


def synthetic_met_chart_html(*, variable: str = "PREC", values: str = "0.1,0,null,-1") -> str:
    if variable == "PREC":
        title = r"ESTACI\u00D3N: CARABAYLLO (CRB) - Lima Norte"
        yaxis = "Milimetros/minuto"
        series_name = "Precipitacion"
    else:
        title = r"ESTACI\u00D3N: CARABAYLLO (CRB) - Lima Norte"
        yaxis = r"Temperatura - \u00b0C"
        series_name = "Temperatura"
    categories = (
        "'08/12/202600:00:','08/12/202601:00:',"
        "'08/12/202602:00:','08/12/202603:00:'"
    )
    return f"""<!DOCTYPE HTML><html><body>
<script type="text/javascript">
Highcharts.chart('container', {{
    chart: {{ type: 'line' }},
    title: {{ text: '{title}' }},
    subtitle: {{ text: '' }},
    xAxis: {{ categories: [{categories}] }},
    yAxis: {{ title: {{ text: '{yaxis}' }} }},
    series: [/*{{
        name: 'ECA',
        data: [ //echo $eca;
        ] }},*/ {{
        name: '{series_name}',
        marker: {{ radius: 0, }},
        data: [{values},]
    }}]
}});
</script></body></html>"""


def synthetic_empty_met_chart() -> str:
    return (
        "<!DOCTYPE HTML><html><body><script>"
        "Highcharts.chart('container', { chart: { type: 'line' },"
        " title: { text: 'ESTACI\\u00D3N: ESTACION VACIA (EMP) - Lima Sur' },"
        " subtitle: { text: '' },"
        " xAxis: { categories: [] },"
        " yAxis: { title: { text: 'Temperatura - \\u00b0C' } },"
        " series: [{ name: 'Temperatura', marker: { radius: 0 }, data: [] }]"
        "});"
        "</script></body></html>"
    )


# ------------------------------------------------------------ parser tests
def test_parse_temperature_label_synthetic_infers_year_and_hour():
    info = parse_temperature_label(
        synthetic_temp_label_html(), reference_date=date(2026, 12, 18)
    )
    assert info["date"] == "2026-12-18"
    assert info["hour"] == 10
    assert info["hour_end"] == 11
    assert info["observed_at"] == "2026-12-18T10:00:00-05:00"
    assert info["precision"] == "hour_interval"
    explicit = parse_temperature_label(
        "<script>var ddmmaaaahh = '1 de Enero de 2026 (Entre las 23 y 24 h.)';</script>"
    )
    assert explicit["date"] == "2026-01-01"
    assert explicit["hour"] == 23
    with pytest.raises(senamhi_module.SenamhiParseError):
        parse_temperature_label("<html>sin etiqueta</html>")


def test_parse_temperature_points_synthetic_maps_department_and_precipitation():
    label = parse_temperature_label(
        synthetic_temp_label_html(), reference_date=date(2026, 12, 18)
    )
    parsed = parse_temperature_points(
        synthetic_temp_points_payload(),
        label_info=label,
        raw_hash="hash-sintetico",
        source_url=TEMP_POINTS_URL,
    )
    assert parsed["stations_detected"] == 3
    assert len(parsed["observations"]) == 4  # 3 temperaturas + 1 lluvia no nula
    assert parsed["precipitation_found"] == 1
    by_name = {station["name"]: station for station in parsed["stations"]}
    assert by_name["ESTACION SINTETICA LIMA"]["department"] == "Lima"
    assert by_name["ESTACION SINTETICA LIMA"]["department_code"] == "15"
    assert by_name["ESTACION SINTETICA CUSCO"]["department"] == "Cusco"
    assert by_name["ESTACION SINTETICA SIN DEPT"]["department"] == "DESCONOCIDO"
    assert by_name["ESTACION SINTETICA SIN DEPT"]["department_code"] == ""
    precip = [o for o in parsed["observations"] if o["variable"] == "precipitation"]
    assert len(precip) == 1 and precip[0]["value"] == 0.0
    assert precip[0]["unit"] == "mm"
    assert all(o["period_type"] == "instant" for o in parsed["observations"])
    assert all(o["source_url"] == TEMP_POINTS_URL for o in parsed["observations"])


def test_parse_air_map_synthetic_js_html_tables_and_missing_values():
    text = synthetic_air_map_html()
    parsed = parse_air_map(text, raw_hash="hash-mapa", source_url=AIR_MAP_URL)
    assert len(parsed["stations"]) == 1
    station = parsed["stations"][0]
    assert station["id"] == "air:00112270"
    assert station["name"] == "SAN BORJA SINTETICA"
    assert station["department"] == "Lima"
    assert station["department_code"] == "15"
    assert station["department_source"] == "province_lima"
    assert station["district"] == "SAN BORJA"
    assert station["latitude"] == -12.10859
    assert station["longitude"] == -77.00769
    assert station["altitude_m"] == 128.0
    assert parsed["quality"] == "no_validado_senamhi"
    # Fila 1: 6 valores; fila 2: 5 valores (PM2.5 vacío); fila 3: -999 inválido.
    assert len(parsed["observations"]) == 16
    assert parsed["invalid"] == 1
    assert parsed["missing"] == 1
    co = next(o for o in parsed["observations"] if o["variable"] == "co")
    assert co["value"] == 1644.5
    assert co["unit"] == "µg/m³"
    assert co["observed_at"] == "2026-12-18T11:00:00-05:00"
    assert co["quality"] == "no_validado_senamhi"
    assert co["raw_hash"] == "hash-mapa"
    assert "fila_cruda" in co["raw_excerpt"]


def test_js_literal_parser_handles_comments_strings_and_unicode():
    script = """
    var locations = [
      ['A\\u00B1', -12.5, -77.0, '02', "<b>Estaci&oacute;n:</b> X", 1],
    ];
    // comentario con 'cosas' y https://ejemplo.invalid
    /* bloque */
    """
    stripped = senamhi_module._strip_js_comments(script)
    parsed = senamhi_module.extract_js_var(stripped, "locations")
    assert parsed[0][0] == "A±"
    assert parsed[0][1] == -12.5
    assert "https://ejemplo.invalid" not in stripped  # el comentario se retiró
    value, pos = senamhi_module.parse_js_literal_at("  {'a': [1, true, null,],}", 0)
    assert value == {"a": [1, True, None]}
    assert pos > 0
    with pytest.raises(senamhi_module.SenamhiParseError):
        _JSLiteralParser("alert(1)").parse()


def test_parse_highcharts_and_air_daily_synthetic_with_eca_and_sentinels():
    chart = parse_highcharts_chart(synthetic_daily_chart_html())
    assert chart["title"] == "ESTACIÓN: SAN BORJA () - Lima Centro"
    assert "µg/m3" in chart["yaxis_title"]
    assert chart["categories"][0] == "01/12/2026"
    assert len(chart["series"]) == 2
    assert chart["series"][0]["name"].startswith("ECA")
    station = {"id": "air:00112270", "name": "SAN BORJA SINTETICA", "station_code": "00112270"}
    parsed = parse_air_daily_chart(
        synthetic_daily_chart_html(),
        station=station,
        variable="pm25",
        raw_hash="hash-dia",
        source_url=AIR_DAILY_URL,
    )
    assert parsed["series_name"].startswith("Material Particulado")
    assert [o["observed_date"] for o in parsed["observations"]] == [
        "2026-12-01",
        "2026-12-04",
    ]
    assert all(o["period_type"] == "daily" for o in parsed["observations"])
    assert parsed["invalid"] == 1  # -999 descartado
    assert parsed["missing"] == 1  # null no se convierte en 0
    assert parsed["observations"][0]["raw_hash"] == "hash-dia"
    assert "valor_crudo" in parsed["observations"][0]["raw_excerpt"]


def test_parse_met_hourly_synthetic_normalizes_precip_and_maps_zone():
    station_meta = {
        "id": "met:111286",
        "name": "CARABAYLLO (CRB)",
        "station_code": "111286",
    }
    parsed = parse_met_hourly_chart(
        synthetic_met_chart_html(variable="PREC", values="0.1,0,null,-1"),
        station_code=station_meta["station_code"],
        variable="precipitation",
        raw_hash="hash-met",
        source_url=MET_HOURLY_URL,
    )
    assert parsed["yaxis_title"] == "Milimetros/minuto"
    assert parsed["station"]["department"] == "Lima"
    assert parsed["station"]["department_code"] == "15"
    assert parsed["station"]["department_source"] == "chart_zone_lima"
    assert parsed["station"]["name"] == "CARABAYLLO (CRB)"
    # 0.1 mm/min -> 6 mm/h; 0 real -> 0; null faltante; -1 inválido.
    assert [o["value"] for o in parsed["observations"]] == [6.0, 0.0]
    assert [o["observed_at"] for o in parsed["observations"]] == [
        "2026-12-08T00:00:00-05:00",
        "2026-12-08T01:00:00-05:00",
    ]
    assert parsed["invalid"] == 1 and parsed["missing"] == 1
    assert all(o["unit"] == "mm" for o in parsed["observations"])
    assert "unidad_origen" in parsed["observations"][0]["raw_excerpt"]
    temp = parse_met_hourly_chart(
        synthetic_met_chart_html(variable="TEMP", values="22.5,null,21.0,-999"),
        station_code="111286",
        variable="temperature",
        raw_hash="hash-met",
        source_url=MET_HOURLY_URL,
    )
    assert [o["value"] for o in temp["observations"]] == [22.5, 21.0]
    assert temp["invalid"] == 1 and temp["missing"] == 1
    assert all(o["unit"] == "°C" for o in temp["observations"])
    empty = parse_met_hourly_chart(
        synthetic_empty_met_chart(),
        station_code="999999",
        variable="temperature",
        raw_hash="hash-vacio",
        source_url=MET_HOURLY_URL,
    )
    assert empty["observations"] == []
    assert empty["category_count"] == 0


def test_request_with_retries_retry_after_and_official_host_only():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, request=request)
        if calls["n"] == 2:
            return httpx.Response(503, request=request)
        return httpx.Response(200, content=b"ok", request=request)

    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(round(float(delay), 2))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            response, attempts = await request_with_retries(
                client,
                "GET",
                TEMP_PAGE_URL,
                max_attempts=3,
                sleep_func=fake_sleep,
            )
        assert response is not None and response.status_code == 200
        assert len(attempts) == 3
        assert sleeps == [2.0, 3.0]
        with pytest.raises(senamhi_module.SenamhiSourceError):
            _official_url("https://example.org/mapas/mapa-monitoreo-temp/index-ms.php")
        with pytest.raises(senamhi_module.SenamhiSourceError):
            _official_url("http://www.senamhi.gob.pe/mapas/mapa-monitoreo-temp/index-ms.php")
        with pytest.raises(senamhi_module.SenamhiSourceError):
            _official_url("https://www.senamhi.gob.pe/otra/ruta.php")
        redirect = httpx.MockTransport(
            lambda request: httpx.Response(
                302,
                headers={"Location": "https://example.org/fuera"},
                request=request,
            )
        )
        async with httpx.AsyncClient(
            transport=redirect, follow_redirects=False
        ) as client:
            resp, attempts_redirect = await request_with_retries(
                client, "GET", TEMP_PAGE_URL, max_attempts=1, sleep_func=fake_sleep
            )
            assert resp is not None and resp.status_code == 302
            assert attempts_redirect[-1]["status"] == 302
            # El cliente del conector no sigue redirecciones fuera del dominio.
            assert len(resp.history) == 0

    asyncio.run(run())


def test_circuit_breaker_opens_after_consecutive_network_failures(tmp_path: Path):
    settings = make_settings(tmp_path)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectTimeout("timeout simulado", request=request)

    async def fake_sleep(_delay: float) -> None:
        return None

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as client:
            sync = SenamhiSync(settings, client, sleep_func=fake_sleep)
            with pytest.raises(senamhi_module.SenamhiSourceError):
                await sync._fetch("run-test", "fuente1", "GET", TEMP_PAGE_URL)
            assert sync.circuit_open is False
            assert calls["n"] == 3  # 3 intentos con backoff en la 1.ª petición
            with pytest.raises(senamhi_module.SenamhiSourceError):
                await sync._fetch("run-test", "fuente2", "GET", TEMP_PAGE_URL)
            assert sync.circuit_open is True
            assert calls["n"] == 6  # 2.ª petición también agotó sus 3 intentos
            with pytest.raises(senamhi_module.SenamhiSourceError) as excinfo:
                await sync._fetch("run-test", "fuente3", "GET", TEMP_PAGE_URL)
            assert "circuito abierto" in str(excinfo.value)
            assert calls["n"] == 6  # no se insiste más contra la fuente

    asyncio.run(run())


# -------------------------------------------------- persistencia y agregados
def _seed_observations(settings: Settings) -> None:
    init_db(settings)
    stamp = now_iso()
    station_l = {
        "id": "temp:lima-test:-12.0:-77.0",
        "station_code": "",
        "name": "LIMA TEST",
        "department": "Lima",
        "department_code": "15",
        "province": "LIMA",
        "district": "LIMA",
        "latitude": -12.0,
        "longitude": -77.0,
        "altitude_m": 100.0,
        "network": "temperatura_actual",
        "department_source": "senamhi_coddpto",
        "raw_json": "{}",
    }
    station_u = {
        "id": "met:111286",
        "station_code": "111286",
        "name": "CARABAYLLO (CRB)",
        "department": "DESCONOCIDO",
        "department_code": "",
        "province": "",
        "district": "",
        "latitude": None,
        "longitude": None,
        "altitude_m": None,
        "network": "red_met_historica_lima",
        "department_source": "unknown",
        "raw_json": "{}",
    }
    observation_base = {
        "unit": "°C",
        "observed_hour": None,
        "period_type": "daily",
        "quality": "reportado_senamhi",
        "source_url": "https://www.senamhi.gob.pe/fixture",
        "raw_hash": "h",
        "raw_excerpt": "{}",
    }
    observations = [
        # Lima: 27 días de 31 con media diaria (incompleto) y un duplicado
        # intradía en un día con media diaria que NO debe doble contar.
        {
            **observation_base,
            "station_id": station_l["id"],
            "variable": "temperature",
            "value": 20.0 + index,
            "observed_at": f"2026-12-{index + 1:02d}T00:00:00-05:00",
            "observed_date": f"2026-12-{index + 1:02d}",
        }
        for index in range(27)
    ] + [
        {
            **observation_base,
            "station_id": station_l["id"],
            "variable": "temperature",
            "unit": "°C",
            "value": 99.0,  # valor intradía que se ignora si hay media diaria
            "observed_at": "2026-12-01T10:00:00-05:00",
            "observed_date": "2026-12-01",
            "observed_hour": 10,
            "period_type": "instant",
        },
        # Departamento desconocido: precipitación horaria normalizada (2 horas).
        {
            **observation_base,
            "station_id": station_u["id"],
            "variable": "precipitation",
            "unit": "mm",
            "value": 0.5,
            "observed_at": "2026-12-01T00:00:00-05:00",
            "observed_date": "2026-12-01",
            "observed_hour": 0,
            "period_type": "hourly",
        },
        {
            **observation_base,
            "station_id": station_u["id"],
            "variable": "precipitation",
            "unit": "mm",
            "value": 0.25,
            "observed_at": "2026-12-01T01:00:00-05:00",
            "observed_date": "2026-12-01",
            "observed_hour": 1,
            "period_type": "hourly",
        },
    ]
    with db(settings) as conn:
        result = _apply_payload(
            conn,
            stations=[station_l, station_u],
            observations=observations,
            stamp=stamp,
        )
        # Reaplicar los mismos datos debe contar duplicados y no crear filas.
        again = _apply_payload(
            conn,
            stations=[station_l, station_u],
            observations=observations,
            stamp=stamp,
        )
    assert result["new"] == len(observations)
    assert again["new"] == 0 and again["duplicates"] == len(observations)
    recompute_monthly(settings, [(2026, 12)])


def test_monthly_aggregates_coverage_flags_and_unknown_department(tmp_path: Path):
    settings = make_settings(tmp_path)
    _seed_observations(settings)
    with db(settings) as conn:
        station = conn.execute(
            """SELECT * FROM senamhi_monthly
               WHERE level = 'station' AND variable = 'temperature'"""
        ).fetchone()
        assert station["department"] == "Lima"
        assert station["value"] == pytest.approx(33.0)  # promedio 20..46 (27 días)
        assert station["days_covered"] == 27
        assert station["days_in_month"] == 31
        assert station["missing_days"] == 4
        assert station["is_complete"] == 0
        assert station["coverage_pct"] == pytest.approx(87.1, abs=0.05)
        # La observación intradía del día 1 no alteró la media diaria 20.0.
        assert station["observations_count"] == 28
        precip = conn.execute(
            """SELECT * FROM senamhi_monthly
               WHERE level = 'station' AND variable = 'precipitation'"""
        ).fetchone()
        assert precip["department"] == "DESCONOCIDO"
        assert precip["value"] == pytest.approx(0.75)
        assert precip["aggregation"] == "cumulative"
        assert precip["days_covered"] == 1
        assert precip["is_complete"] == 0
        dept = conn.execute(
            """SELECT * FROM senamhi_monthly
               WHERE level = 'department' AND department_code = '15'
                 AND variable = 'temperature'"""
        ).fetchone()
        assert dept["value"] == pytest.approx(33.0)
        assert dept["stations_observed"] == 1
        assert dept["is_complete"] == 0
        unknown = conn.execute(
            """SELECT * FROM senamhi_monthly
               WHERE level = 'department' AND department = 'DESCONOCIDO'
                 AND variable = 'precipitation'"""
        ).fetchone()
        assert unknown["value"] == pytest.approx(0.75)
    # Validación de filtros y paginación de los endpoints de consulta.
    obs = list_observations(settings, department="Lima", variable="temperature", limit=5)
    assert obs["total"] == 28 and len(obs["items"]) == 5
    assert obs["items"][0]["variable_label"] == "Temperatura"
    monthly = list_monthly(settings, year=2026, month=12, level="station", variable="temperature")
    assert monthly["total"] == 1
    assert monthly["items"][0]["is_complete"] is False
    with pytest.raises(ValueError):
        list_observations(settings, variable="no_existe")
    with pytest.raises(ValueError):
        list_observations(settings, date_from="2026-13-01")


def test_month_complete_has_complete_flag(tmp_path: Path):
    settings = make_settings(tmp_path)
    init_db(settings)
    with db(settings) as conn:
        conn.execute(
            """INSERT INTO senamhi_stations
               (id, name, department, department_code, network,
                department_source, first_seen_at, last_seen_at)
               VALUES ('temp:feb', 'FEB', 'Lima', '15', 'temperatura_actual',
                       'senamhi_coddpto', ?, ?)""",
            (now_iso(), now_iso()),
        )
        for day in range(1, 30):  # febrero 2024 (bisiesto) = 29 días
            conn.execute(
                """INSERT INTO senamhi_observations
                   (station_id, variable, unit, value, observed_at, observed_date,
                    observed_hour, period_type, quality, source_url, raw_hash,
                    raw_excerpt, ingested_at, updated_at)
                   VALUES ('temp:feb', 'temperature', '°C', ?, ?, ?,
                           NULL, 'daily', 'reportado_senamhi', '', 'h', '', ?, ?)""",
                (
                    20.0,
                    f"2024-02-{day:02d}T00:00:00-05:00",
                    f"2024-02-{day:02d}",
                    now_iso(),
                    now_iso(),
                ),
            )
    recompute_monthly(settings, [(2024, 2)])
    result = list_monthly(
        settings, year=2024, month=2, level="station", variable="temperature"
    )
    item = result["items"][0]
    assert item["days_covered"] == 29
    assert item["days_in_month"] == 29
    assert item["coverage_pct"] == 100.0
    assert item["is_complete"] is True
    assert item["missing_days"] == 0


# --------------------------------------------------------------- API + sync
def _mock_transport_handler() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/mapas/mapa-monitoreo-temp/index-ms.php":
            return httpx.Response(
                200,
                content=synthetic_temp_label_html().encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if request.method == "POST" and path == "/mapas/mapa-monitoreo-temp/include/puntos-temperatura-actual-ms.php":
            return httpx.Response(
                200,
                content=json.dumps(
                    synthetic_temp_points_payload(), ensure_ascii=False
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
                request=request,
            )
        if path == "/mapas/mapa-ca-monitoreo/map_data_ca.php":
            return httpx.Response(
                200,
                content=synthetic_air_map_html().encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if path == "/site/sea/www/site/sea/graficas/dato_dia.php":
            return httpx.Response(
                200,
                content=synthetic_daily_chart_html().encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        if path == "/site/sea/www/site/sea/graficas/dato_hora_met.php":
            estacion = request.url.params.get("estacion", "")
            cont = request.url.params.get("cont", "")
            if estacion == "111286" and cont in {"TEMP", "PREC"}:
                html_text = synthetic_met_chart_html(
                    variable=cont,
                    values="0.1,0,null,-1" if cont == "PREC" else "22.5,null,21.0,-999",
                )
            else:
                html_text = synthetic_empty_met_chart()
            return httpx.Response(
                200,
                content=html_text.encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
                request=request,
            )
        return httpx.Response(404, content=b"no encontrado", request=request)

    return httpx.MockTransport(handler)


def test_api_senamhi_sync_status_queries_sources_and_dedupe(tmp_path: Path, monkeypatch):
    settings = make_settings(tmp_path)
    monkeypatch.setattr(senamhi_module, "_lima_today", lambda: date(2026, 12, 18))

    def fake_client(_settings):
        return httpx.AsyncClient(
            transport=_mock_transport_handler(),
            follow_redirects=False,
            headers={"User-Agent": _settings.senamhi_user_agent},
        )

    monkeypatch.setattr(senamhi_module, "_make_client", fake_client)
    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        body = health.json()
        assert body["senamhi_enabled"] is True
        assert body["senamhi_available"] is True
        assert body["senamhi_running"] is False
        assert client.get("/api/senamhi/status").status_code == 401
        assert client.post("/api/senamhi/sync").status_code == 401
        assert client.get("/api/sources/status").status_code == 401

        headers = login(client, ADMIN_EMAIL)
        created_reader = client.post(
            "/api/users",
            headers=headers,
            json={
                "email": "lector@test.local",
                "name": "Lector",
                "password": "lector12345",
                "role": "lector",
            },
        )
        assert created_reader.status_code == 201
        reader_headers = login(client, "lector@test.local", "lector12345")
        assert client.post("/api/senamhi/sync", headers=reader_headers).status_code == 403
        assert client.get("/api/senamhi/status", headers=reader_headers).status_code == 200

        started = client.post("/api/senamhi/sync", headers=headers)
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        assert run_id.startswith("srun_")
        deadline = time.time() + 8.0
        latest = None
        while time.time() < deadline:
            status = client.get("/api/senamhi/status", headers=headers).json()
            latest = status["latest"]
            if not status["running"] and latest and latest["id"] == run_id and latest["status"] != "running":
                break
            time.sleep(0.03)
        assert latest is not None and latest["status"] == "ok", latest
        assert latest["trigger"] == "manual"
        assert latest["duration_ms"] is not None
        assert latest["found"] > 0
        assert latest["new"] > 0
        assert latest["duplicates"] == 0
        assert latest["errors_count"] == 0
        assert latest["retries"] == 0
        assert latest["next_run_at"] is None  # auto-run desactivado en test
        assert status["enabled"] is True and status["available"] is True
        assert status["running"] is False
        assert status["next_run"] is None
        assert status["counts"]["stations"] == 5  # 3 temp + 1 aire + 1 red met
        assert status["counts"]["stations_unknown_department"] == 1
        assert status["counts"]["departments_covered"] == 2  # Lima y Cusco
        assert status["counts"]["observations"] == latest["new"]
        assert status["counts"]["monthly_station_rows"] > 0
        variables = {item["key"]: item for item in status["variables"]}
        assert variables["temperature"]["available"] is True
        assert variables["precipitation"]["available"] is True
        assert variables["pm25"]["available"] is True
        assert variables["pm10"]["available"] is True
        assert variables["so2"]["available"] is True
        assert status["precipitation_status"]["status"] == "ok"
        assert "temperatura_actual" in status["sources"]
        assert status["sources"]["temperatura_actual"]["status"] == "ok"
        assert status["sources"]["calidad_aire_mapa"]["quality"] == "no_validado_senamhi"
        assert len(status["history"]) == 1
        assert "methodology" in status and "monthly" in status["methodology"]

        observations = client.get(
            "/api/senamhi/observations",
            headers=headers,
            params={
                "department": "Lima",
                "variable": "temperature",
                "station_id": "temp:estacion-sintetica-lima:-12.04637:-77.04279",
                "limit": 10,
            },
        )
        assert observations.status_code == 200, observations.text
        obs_payload = observations.json()
        assert obs_payload["total"] == 1
        item = obs_payload["items"][0]
        assert item["station_name"] == "ESTACION SINTETICA LIMA"
        assert item["variable_label"] == "Temperatura"
        assert item["unit"] == "°C"
        assert item["value"] == 21.4
        assert item["raw_hash"]
        assert item["raw_excerpt"]

        monthly = client.get(
            "/api/senamhi/monthly",
            headers=headers,
            params={
                "department": "Lima",
                "year": 2026,
                "month": 12,
                "variable": "temperature",
                "station_id": "temp:estacion-sintetica-lima:-12.04637:-77.04279",
                "level": "station",
            },
        )
        assert monthly.status_code == 200, monthly.text
        month_item = monthly.json()["items"][0]
        assert month_item["value"] == 21.4
        assert month_item["is_complete"] is False
        assert month_item["days_covered"] == 1
        assert month_item["days_in_month"] == 31
        assert month_item["coverage_pct"] == pytest.approx(3.23, abs=0.01)

        bad = client.get(
            "/api/senamhi/observations",
            headers=headers,
            params={"variable": "invalida"},
        )
        assert bad.status_code == 422
        bad_date = client.get(
            "/api/senamhi/observations",
            headers=headers,
            params={"date_from": "2026-13-01"},
        )
        assert bad_date.status_code == 422
        bad_monthly = client.get(
            "/api/senamhi/monthly",
            headers=headers,
            params={"level": "otro"},
        )
        assert bad_monthly.status_code == 422

        sources = client.get("/api/sources/status", headers=headers)
        assert sources.status_code == 200, sources.text
        source_body = sources.json()
        assert source_body["senamhi"]["latest"]["id"] == run_id
        for key in ("papers", "evidence", "radar", "model", "datasets"):
            assert key in source_body
        alias = client.get("/api/sources/sync", headers=headers)
        assert alias.status_code == 200
        assert alias.json()["senamhi"]["latest"]["id"] == run_id
        runs = client.get("/api/senamhi/runs", headers=headers)
        assert runs.status_code == 200
        assert runs.json()["total"] == 1

        audit = client.get("/api/audit", headers=headers)
        actions = [item["action"] for item in audit.json()["items"]]
        assert "senamhi.sync" in actions

        # Segunda corrida: mismos datos -> nuevos 0 y duplicados > 0.
        second = client.post("/api/senamhi/sync", headers=headers)
        assert second.status_code == 202, second.text
        second_id = second.json()["run_id"]
        deadline = time.time() + 8.0
        second_latest = None
        while time.time() < deadline:
            status2 = client.get("/api/senamhi/status", headers=headers).json()
            second_latest = status2["latest"]
            if (
                not status2["running"]
                and second_latest
                and second_latest["id"] == second_id
                and second_latest["status"] != "running"
            ):
                break
            time.sleep(0.03)
        assert second_latest is not None
        assert second_latest["status"] == "ok", second_latest
        assert second_latest["new"] == 0
        assert second_latest["duplicates"] == second_latest["found"]
        assert second_latest["updated"] == 0
        # El crudo quedó guardado comprimido con SHA-256 verificable.
        with db(settings) as conn:
            raw_rows = conn.execute(
                "SELECT * FROM senamhi_raw WHERE run_id = ?", (run_id,)
            ).fetchall()
            assert raw_rows
            sample = raw_rows[0]
            content = zlib.decompress(sample["content"])
            assert senamhi_module._hash_bytes(content) == sample["sha256"]
            assert sample["bytes"] == len(content)
            assert sample["url"].startswith("https://www.senamhi.gob.pe/")
            monthly_count = conn.execute(
                "SELECT COUNT(*) AS n FROM senamhi_monthly"
            ).fetchone()["n"]
            assert monthly_count > 0
        # Health refleja que ya no corre.
        assert client.get("/api/health").json()["senamhi_running"] is False


def test_api_sync_returns_503_when_disabled(tmp_path: Path):
    settings = make_settings(tmp_path, senamhi_enabled=False)
    app = create_app(settings)
    with TestClient(app) as client:
        headers = login(client, ADMIN_EMAIL)
        response = client.post("/api/senamhi/sync", headers=headers)
        assert response.status_code == 503
        status = client.get("/api/senamhi/status", headers=headers).json()
        assert status["enabled"] is False
        health = client.get("/api/health").json()
        assert health["senamhi_enabled"] is False
        audit = client.get("/api/audit", headers=headers).json()
        assert any(
            item["action"] == "senamhi.sync" and "error" in item["detail"]
            for item in audit["items"]
        )


def test_manager_busy_and_autorun_after_startup(tmp_path: Path, monkeypatch):
    settings = make_settings(
        tmp_path,
        senamhi_autorun=True,
        senamhi_interval_minutes=1,
        senamhi_initial_delay_seconds=0.01,
    )
    calls: list[dict] = []

    async def fake_run(self, run_id, **kwargs):
        calls.append({"run_id": run_id, **kwargs})
        finish_senamhi_run(
            self.settings,
            run_id,
            "ok",
            counts={"found": 1, "new": 1, "errors_count": 0, "retries": 0, "invalid": 0},
            variables={"temperature": 1},
            sources={"temperatura_actual": {"status": "ok"}},
            errors=[],
            stations_count=1,
            message="auto run de prueba (sin red)",
            duration_ms=1,
        )
        return {"run_id": run_id, "status": "ok"}

    class FakeClient:
        async def aclose(self):
            return None

    monkeypatch.setattr(senamhi_module, "_make_client", lambda _s: FakeClient())
    monkeypatch.setattr(SenamhiSync, "run", fake_run)
    app = create_app(settings)
    with TestClient(app) as client:
        deadline = time.time() + 3.0
        latest = None
        while time.time() < deadline:
            latest = latest_senamhi_run(settings)
            if latest and latest["status"] == "ok":
                break
            time.sleep(0.02)
        assert latest is not None and latest["status"] == "ok"
        assert latest["trigger"] == "auto"
        assert len(calls) >= 1
        headers = login(client, ADMIN_EMAIL)
        status = client.get("/api/senamhi/status", headers=headers).json()
        assert status["autorun"] is True
        assert status["latest"]["trigger"] == "auto"
        assert status["next_run"] is not None
        # Mientras corre otra sincronización, el manager rechaza solaparse.
        manager: SenamhiManager = app.state.senamhi
        manager._running = True
        try:
            with pytest.raises(SenamhiBusyError):
                manager.start(trigger="manual")
        finally:
            manager._running = False


def test_init_db_migration_adds_senamhi_tables_without_touching_legacy(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    with sqlite3.connect(settings.db_path) as conn:
        conn.execute("CREATE TABLE legacy_note (id INTEGER PRIMARY KEY, text TEXT)")
        conn.execute("INSERT INTO legacy_note (text) VALUES ('conservar')")
    init_db(settings)
    with db(settings) as conn:
        assert conn.execute("SELECT text FROM legacy_note").fetchone()["text"] == "conservar"
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {
            "senamhi_stations",
            "senamhi_observations",
            "senamhi_monthly",
            "senamhi_runs",
            "senamhi_raw",
        } <= tables
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
