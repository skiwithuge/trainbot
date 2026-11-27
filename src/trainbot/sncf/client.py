"""Async client for the SNCF / Navitia API."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo
import httpx

from trainbot.sncf.models import CommuteDirection, CommuteStatus, TrainDeparture

logger = logging.getLogger(__name__)

SNCF_API_BASE = "https://api.sncf.com/v1/coverage/sncf"


class SncfClient:
    """Client for retrieving real-time TER train departures and disruptions."""

    def __init__(self, api_key: str, timezone: str = "Europe/Paris", mock_mode: bool = False):
        self.api_key = api_key
        self.tz = ZoneInfo(timezone)
        self.mock_mode = mock_mode

    def _parse_api_datetime(self, dt_str: str) -> datetime:
        """Parse Navitia API datetime format YYYYMMDDTHHMMSS into timezone-aware datetime."""
        # e.g. "20260928T161500"
        naive = datetime.strptime(dt_str, "%Y%m%dT%H%M%S")
        return naive.replace(tzinfo=self.tz)

    async def get_next_trains(
        self,
        direction: CommuteDirection,
        count: int = 4,
        from_time: datetime | None = None,
    ) -> CommuteStatus:
        """Fetch next direct TER trains for the given direction with real-time status."""
        if self.mock_mode or not self.api_key:
            return self._generate_mock_status(direction, from_time)

        now = from_time or datetime.now(self.tz)
        dt_param = now.strftime("%Y%m%dT%H%M%S")

        params = {
            "from": direction.origin_id,
            "to": direction.destination_id,
            "datetime": dt_param,
            "datetime_represents": "departure",
            "data_freshness": "realtime",
            "min_nb_journeys": max(count * 2, 6),
            "forbidden_uris[]": "physical_mode:LongDistanceTrain",
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                response = await client.get(
                    f"{SNCF_API_BASE}/journeys",
                    params=params,
                    auth=(self.api_key, ""),
                )
                response.raise_for_status()
                data = response.json()
            except httpx.HTTPStatusError as exc:
                logger.error(
                    "SNCF API HTTP error %s for URL %s: %s",
                    exc.response.status_code,
                    exc.request.url,
                    exc.response.text,
                )
                if exc.response.status_code == 404:
                    try:
                        err_data = exc.response.json()
                        err_id = err_data.get("error", {}).get("id", "")
                        if "journey" in err_id or "solution" in err_id:
                            logger.info("SNCF API returned no journeys for this timeframe.")
                            return CommuteStatus(direction=direction, query_time=now, departures=[])
                    except Exception:
                        pass
                raise RuntimeError(f"Erreur API SNCF ({exc.response.status_code})") from exc
            except Exception as exc:
                logger.error("Failed to connect to SNCF API: %s", exc)
                raise RuntimeError("Impossible de joindre le service SNCF pour le moment.") from exc

        return self._parse_journeys_response(data, direction, now, count)

    @staticmethod
    def _format_disruption_text(dis: dict[str, Any]) -> str:
        """Format disruption title and message into clear HTML text."""
        import html
        title = (dis.get("title") or "").strip()
        msg_texts = [
            (m.get("text") or "").strip()
            for m in dis.get("messages") or []
            if (m.get("text") or "").strip()
        ]
        full_msg = " ".join(msg_texts)

        safe_title = html.escape(title)
        safe_msg = html.escape(full_msg)

        if safe_title and safe_msg and title.lower() not in full_msg.lower():
            return f"<b>{safe_title}</b> : <i>{safe_msg}</i>"
        if safe_title and not safe_msg:
            return f"<b>{safe_title}</b>"
        return f"<i>{safe_msg}</i>" if safe_msg else safe_title

    def _matches_train(
        self,
        dis: dict[str, Any],
        train_number: str,
        vj_id: str | None,
        section_disruption_ids: set[str],
    ) -> bool:
        """Check if a disruption belongs to this specific train."""
        # 1. Match direct disruption ID
        dis_id = dis.get("id")
        if dis_id and dis_id in section_disruption_ids:
            return True

        # 2. Match impacted objects (vehicle journey or train code)
        for imp in dis.get("impacted_objects", []):
            pt_obj = imp.get("pt_object", {})
            pt_id = pt_obj.get("id", "")
            pt_name = pt_obj.get("name", "")

            # Match vehicle journey ID
            if vj_id:
                clean_vj = vj_id.replace("vehicle_journey:", "")
                if clean_vj and clean_vj in pt_id:
                    return True

            # Match train number (e.g. 86087 in 'SNCF:2026-09-28:86087:...' or 'ZOU ! N°86087')
            if train_number:
                if f":{train_number}:" in pt_id or train_number in pt_name:
                    return True

        return False

    def _parse_journeys_response(
        self,
        data: dict[str, Any],
        direction: CommuteDirection,
        query_time: datetime,
        count: int,
    ) -> CommuteStatus:
        """Parse raw Navitia journeys response into typed CommuteStatus."""
        departures: list[TrainDeparture] = []
        all_disruptions = data.get("disruptions", [])
        matched_disruption_ids: set[str] = set()

        journeys = data.get("journeys", [])
        for journey in journeys:
            # Only consider direct journeys
            if journey.get("nb_transfers", 0) > 0:
                continue

            status_str = journey.get("status", "")
            is_cancelled = status_str == "NO_SERVICE"

            # Find the main public transport section
            pt_section = None
            for section in journey.get("sections", []):
                if section.get("type") == "public_transport":
                    pt_section = section
                    break

            if not pt_section:
                continue

            disp_info = pt_section.get("display_informations", {})
            commercial_mode = disp_info.get("commercial_mode", "").strip()
            network = disp_info.get("network", "").strip()
            physical_mode = disp_info.get("physical_mode", "").lower()

            # Exclude replacement buses and coaches (rail trains only)
            if any(road_mode in physical_mode for road_mode in ("bus", "coach", "car", "autocar")):
                continue

            # Exclude long-distance services
            comm_upper = commercial_mode.upper()
            excluded_modes = ("TGV", "OUIGO", "INTERCIT", "EUROSTAR", "FRECCIAROSSA")
            if any(excl in comm_upper for excl in excluded_modes):
                continue

            # Match regional services: TER, ZOU!, or Région Sud
            net_upper = network.upper()
            is_regional = (
                "TER" in comm_upper
                or "ZOU" in comm_upper
                or "TER" in net_upper
                or "ZOU" in net_upper
                or "REGION" in net_upper
            )
            if not is_regional:
                continue

            display_mode = commercial_mode if commercial_mode else "TER"
            train_number = (
                disp_info.get("trip_short_name")
                or disp_info.get("headsign")
                or disp_info.get("code")
                or display_mode
            )
            destination = disp_info.get("direction", direction.destination_name)

            # Scheduled vs Realtime departure times (prefer boarding stop call)
            origin_stop = None
            stop_date_times = pt_section.get("stop_date_times", [])
            if stop_date_times:
                origin_stop = stop_date_times[0]

            if origin_stop:
                sched_str = origin_stop.get("base_departure_date_time") or origin_stop.get("departure_date_time")
                real_str = origin_stop.get("departure_date_time") or sched_str
            else:
                sched_str = pt_section.get("base_departure_date_time") or pt_section.get("departure_date_time")
                real_str = pt_section.get("departure_date_time") or sched_str

            if not sched_str:
                continue

            scheduled_dt = self._parse_api_datetime(sched_str)
            realtime_dt = self._parse_api_datetime(real_str)

            delay_minutes = int((realtime_dt - scheduled_dt).total_seconds() // 60)

            # Extract platform if available
            platform = None
            if origin_stop and origin_stop.get("stop_point"):
                platform = origin_stop["stop_point"].get("platform_code")
            if not platform:
                from_stop = pt_section.get("from", {}).get("stop_point", {})
                platform = from_stop.get("platform_code")

            # Extract vehicle journey ID and direct disruption IDs
            vj_id = None
            for link in pt_section.get("links", []):
                if link.get("type") == "vehicle_journey":
                    vj_id = link.get("id")

            section_disruption_ids: set[str] = set()
            for link in disp_info.get("links", []):
                if link.get("type") == "disruption":
                    section_disruption_ids.add(link.get("id", ""))

            # Extract train-specific disruptions and operational notices (e.g. Toilettes hors service)
            section_disruptions: list[str] = []

            # 1. Match from root disruptions via vehicle journey / train number / ID
            for dis in all_disruptions:
                if self._matches_train(dis, train_number, vj_id, section_disruption_ids):
                    text = self._format_disruption_text(dis)
                    if text and text not in section_disruptions:
                        section_disruptions.append(text)
                    if dis.get("id"):
                        matched_disruption_ids.add(dis["id"])

            # 2. Check inline section disruptions
            for dis in pt_section.get("disruptions", []):
                text = self._format_disruption_text(dis)
                if text and text not in section_disruptions:
                    section_disruptions.append(text)
                if dis.get("id"):
                    matched_disruption_ids.add(dis["id"])

            departures.append(
                TrainDeparture(
                    train_number=train_number,
                    commercial_mode=display_mode,
                    destination=destination,
                    scheduled_departure=scheduled_dt,
                    realtime_departure=realtime_dt,
                    delay_minutes=delay_minutes,
                    is_cancelled=is_cancelled,
                    platform=platform,
                    disruptions=section_disruptions,
                )
            )

            if len(departures) >= count:
                break

        # Only retain general disruptions that aren't tied to an individual train
        general_disruptions: list[str] = []
        for dis in all_disruptions:
            if dis.get("id") and dis["id"] in matched_disruption_ids:
                continue
            text = self._format_disruption_text(dis)
            if text and text not in general_disruptions:
                general_disruptions.append(text)

        return CommuteStatus(
            direction=direction,
            query_time=query_time,
            departures=departures,
            general_disruptions=sorted(general_disruptions),
        )

    def _generate_mock_status(
        self,
        direction: CommuteDirection,
        from_time: datetime | None = None,
    ) -> CommuteStatus:
        """Provide realistic mock train departures for testing and development."""
        from datetime import timedelta

        base_time = from_time or datetime.now(self.tz)
        mock_departures = [
            TrainDeparture(
                train_number="86012",
                commercial_mode="TER",
                destination="Vintimille" if direction == CommuteDirection.ANTIBES_TO_NICE else "Grasse",
                scheduled_departure=base_time + timedelta(minutes=10),
                realtime_departure=base_time + timedelta(minutes=10),
                delay_minutes=0,
                is_cancelled=False,
                platform="A",
            ),
            TrainDeparture(
                train_number="86016",
                commercial_mode="TER",
                destination="Nice-Ville" if direction == CommuteDirection.ANTIBES_TO_NICE else "Cannes-la-Bocca",
                scheduled_departure=base_time + timedelta(minutes=25),
                realtime_departure=base_time + timedelta(minutes=37),
                delay_minutes=12,
                is_cancelled=False,
                platform="B",
                disruptions=["Retard de 12 min suite à une régulation du trafic."],
            ),
            TrainDeparture(
                train_number="86020",
                commercial_mode="TER",
                destination="Monaco Monte-Carlo" if direction == CommuteDirection.ANTIBES_TO_NICE else "Les Arcs Draguignan",
                scheduled_departure=base_time + timedelta(minutes=45),
                realtime_departure=base_time + timedelta(minutes=45),
                delay_minutes=0,
                is_cancelled=False,
                platform="A",
            ),
            TrainDeparture(
                train_number="86024",
                commercial_mode="TER",
                destination="Vintimille" if direction == CommuteDirection.ANTIBES_TO_NICE else "Grasse",
                scheduled_departure=base_time + timedelta(minutes=60),
                realtime_departure=base_time + timedelta(minutes=60),
                delay_minutes=0,
                is_cancelled=True,
                platform=None,
                disruptions=["Train supprimé en raison d'une panne de matériel."],
            ),
        ]

        return CommuteStatus(
            direction=direction,
            query_time=base_time,
            departures=mock_departures,
            general_disruptions=["Travaux de maintenance nocturne prévus sur l'axe Cannes-Nice."],
        )
