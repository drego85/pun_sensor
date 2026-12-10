"""Reject ambiguous or malformed market intervals before replacing good data."""

from copy import deepcopy
from datetime import date, timedelta
from io import BytesIO
from zipfile import ZipFile

import defusedxml.ElementTree as ET
import pytest

from custom_components.pun_sensor.coordinator import _parse_download
from custom_components.pun_sensor.interfaces import Fascia, PunData, Zona
from custom_components.pun_sensor.utils import get_total_hours

from .test_sensor import GME_URL


def modified_archive(payload, modify):
    """Modify synthetic XML records while retaining the rest of the archive."""
    output = BytesIO()
    with ZipFile(BytesIO(payload)) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            root = ET.fromstring(source.read(name))
            extra = modify(name, root)
            target.writestr(name, ET.tostring(root))
            if extra:
                target.writestr(f"copy-{name}", ET.tostring(root))
    return output.getvalue()


@pytest.mark.parametrize("quarterly", [False, True])
@pytest.mark.parametrize("extra_file", [False, True])
def test_duplicate_intervals_are_rejected(price_archive, quarterly, extra_file):
    """Duplicate files and duplicate records must not bias monthly averages."""
    day = date(2026, 11, 12)
    valid = price_archive([day])
    previous = _parse_download(valid, PunData(), day)
    old_monthly = previous.pun[Fascia.MONO].copy()

    def duplicate(name, root):
        if ("Prezzi15" in name) != quarterly:
            return False
        if not extra_file:
            root.append(deepcopy(root[0]))
        return extra_file

    with pytest.raises(ValueError, match="duplicat"):
        _parse_download(modified_archive(valid, duplicate), previous, day)
    assert previous.pun[Fascia.MONO] == old_monthly


@pytest.mark.parametrize("quarterly", [False, True])
@pytest.mark.parametrize(
    "day", [date(2026, 3, 29), date(2026, 11, 12), date(2026, 10, 25)]
)
def test_out_of_day_periods_are_rejected(price_archive, quarterly, day):
    """Do not spill a nominal extra interval into tomorrow, including DST."""
    valid = price_archive([day])
    previous = _parse_download(valid, PunData(), day)

    def append_extra(name, root):
        if ("Prezzi15" in name) == quarterly:
            record = deepcopy(root[-1])
            tag = "Periodo" if quarterly else "Ora"
            record.find(tag).text = str(len(root) + 1)
            root.append(record)
        return False

    with pytest.raises(ValueError, match="non valido"):
        _parse_download(modified_archive(valid, append_extra), previous, day)


@pytest.mark.parametrize("quarterly", [False, True])
def test_record_dates_must_match_file_date(price_archive, quarterly):
    """A mixed-date XML must not silently relabel another day's price."""
    day = date(2026, 11, 12)
    valid = price_archive([day])

    def change_date(name, root):
        if ("Prezzi15" in name) == quarterly:
            root[-1].find("Data").text = "20261113"
        return False

    with pytest.raises(ValueError, match="Data incoerente"):
        _parse_download(modified_archive(valid, change_date), PunData(), day)


@pytest.mark.parametrize(
    "day", [date(2026, 3, 29), date(2026, 10, 25), date(2026, 12, 10)]
)
def test_partial_zonal_download_keeps_exact_valid_intervals(price_archive, day):
    """Keep prior values for exact periods, preferring new values including zero."""
    tomorrow = day + timedelta(days=1)
    initial = PunData()
    initial.zona = Zona.NORD
    previous = _parse_download(price_archive([day, tomorrow]), initial, day)
    previous.prezzi_zonali["2025-01-01 00:00:00+01:00"] = 0.3

    def remove_zone(_name, root):
        root[0].remove(root[0].find("NORD"))
        return False

    blob = modified_archive(price_archive([day], "0,0"), remove_zone)
    merged = _parse_download(blob, previous, day)
    cold = _parse_download(blob, initial, day)
    for curve, scale in (("prezzi_zonali", 1), ("prezzi_zonali_15min", 4)):
        coverage = merged.copertura_zonale[curve]
        assert coverage[day.isoformat()] == {
            "attesi": scale * get_total_hours(day),
            "scaricati": scale * get_total_hours(day) - 1,
            "da_cache": 1,
        }
        assert coverage[tomorrow.isoformat()]["da_cache"] == scale * get_total_hours(
            tomorrow
        )
        merged_prices = getattr(merged, curve)
        assert "2025-01-01 00:00:00+01:00" not in merged_prices
        first = next(iter(merged_prices))
        assert first not in getattr(cold, curve)
        assert merged_prices[first] == 0.1
        assert list(merged_prices.values())[1] == 0.0
        assert getattr(previous, curve)[first] == 0.1


async def test_zonal_partial_download_keeps_state_and_retries(
    hass, config_entry, freezer, aioclient_mock, price_archive
):
    """An incomplete zonal payload is visible and retried, not a clean success."""
    freezer.move_to("2026-12-10T09:00:00+00:00")
    day = date(2026, 12, 10)
    aioclient_mock.get(GME_URL, content=price_archive([day]))
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data["pun_sensor"][config_entry.entry_id]
    await coordinator.update_pun()
    assert coordinator.last_update_success
    retries = len(coordinator.web_retries)

    def remove_zone(_name, root):
        for row in root:
            row.remove(row.find("NORD"))
        return False

    aioclient_mock.clear_requests()
    broken = modified_archive(price_archive([day], "200,0"), remove_zone)
    aioclient_mock.get(GME_URL, content=broken)
    await coordinator.update_pun()
    assert not coordinator.last_update_success
    assert len(coordinator.web_retries) == retries - 1
    state = hass.states.get("sensor.pun_prezzo_zonale")
    assert float(state.state) == pytest.approx(0.1)
    assert state.attributes["copertura_download"][day.isoformat()] == {
        "attesi": 24,
        "scaricati": 0,
        "da_cache": 24,
    }
    assert await hass.config_entries.async_unload(config_entry.entry_id)
