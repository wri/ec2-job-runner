"""Live spot and on-demand prices, and building the list of launch options."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from botocore.exceptions import ClientError


@dataclass(frozen=True)
class LaunchOption:
    instance_type: str
    availability_zone: str
    spot: bool
    price: float | None  # $/hour for the chosen pricing model (spot price in that zone, or on-demand)
    on_demand_price: float | None

    @property
    def savings(self) -> float | None:
        if not self.spot or self.price is None or not self.on_demand_price:
            return None
        return 1 - self.price / self.on_demand_price


def parse_on_demand_price(product: dict) -> float | None:
    """Pull the hourly USD price out of one Pricing API product."""
    for term in product.get("terms", {}).get("OnDemand", {}).values():
        for dimension in term.get("priceDimensions", {}).values():
            usd = float(dimension.get("pricePerUnit", {}).get("USD", "0") or 0)
            if usd > 0:
                return usd
    return None


def on_demand_prices(session, instance_types: list[str], region: str) -> dict[str, float]:
    """On-demand Linux prices. The Pricing API only has endpoints in a few regions; us-east-1 is one."""
    client = session.client("pricing", region_name="us-east-1")
    prices: dict[str, float] = {}
    for instance_type in instance_types:
        filters = {
            "instanceType": instance_type,
            "regionCode": region,
            "operatingSystem": "Linux",
            "tenancy": "Shared",
            "preInstalledSw": "NA",
            "capacitystatus": "Used",
            "licenseModel": "No License required",
        }
        response = client.get_products(
            ServiceCode="AmazonEC2",
            Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()],
            MaxResults=10,
        )
        for item in response.get("PriceList", []):
            price = parse_on_demand_price(json.loads(item))
            if price is not None:
                prices[instance_type] = price
                break
    return prices


def spot_prices(ec2, instance_types: list[str], zones: list[str]) -> dict[tuple[str, str], float]:
    """Current spot price for each (instance type, zone) pair, limited to the given zones."""
    paginator = ec2.get_paginator("describe_spot_price_history")
    latest: dict[tuple[str, str], tuple[datetime, float]] = {}
    pages = paginator.paginate(
        InstanceTypes=instance_types,
        ProductDescriptions=["Linux/UNIX"],
        StartTime=datetime.now(UTC),
    )
    for page in pages:
        for entry in page["SpotPriceHistory"]:
            key = (entry["InstanceType"], entry["AvailabilityZone"])
            if key[1] not in zones:
                continue
            if key not in latest or entry["Timestamp"] > latest[key][0]:
                latest[key] = (entry["Timestamp"], float(entry["SpotPrice"]))
    return {key: price for key, (_, price) in latest.items()}


def offered_zones(ec2, instance_types: list[str], zones: list[str]) -> dict[str, list[str]]:
    """Which of the given zones offer each instance type."""
    response = ec2.describe_instance_type_offerings(
        LocationType="availability-zone",
        Filters=[{"Name": "instance-type", "Values": instance_types}],
    )
    offered: dict[str, list[str]] = {t: [] for t in instance_types}
    for offering in response["InstanceTypeOfferings"]:
        if offering["Location"] in zones:
            offered[offering["InstanceType"]].append(offering["Location"])
    return {t: sorted(zs) for t, zs in offered.items()}


def build_options(
    instance_types: list[str],
    spot: bool,
    zones_by_type: dict[str, list[str]],
    on_demand: dict[str, float],
    spot_by_type_zone: dict[tuple[str, str], float],
) -> list[LaunchOption]:
    """One option per instance type, cheapest first. Spot options use the zone with the lowest spot price."""
    options = []
    for instance_type in instance_types:
        zones = zones_by_type.get(instance_type, [])
        if not zones:
            continue
        if spot:
            priced = [
                (spot_by_type_zone[(instance_type, z)], z) for z in zones if (instance_type, z) in spot_by_type_zone
            ]
            if priced:
                price, zone = min(priced)
            else:
                price, zone = None, zones[0]
        else:
            price, zone = on_demand.get(instance_type), zones[0]
        options.append(LaunchOption(instance_type, zone, spot, price, on_demand.get(instance_type)))
    return sorted(options, key=lambda o: (o.price is None, o.price or 0, o.instance_type))


def zone_order(option: LaunchOption, zones: list[str], spot_by_type_zone: dict[tuple[str, str], float]) -> list:
    """The zones to try for the chosen option if a launch fails for lack of capacity: its own zone first, then the
    rest (for spot, cheapest first; zones without a spot price last). Returns (zone, price) pairs."""

    def price(zone):
        if option.spot:
            return spot_by_type_zone.get((option.instance_type, zone))
        return option.price

    others = sorted(
        (z for z in zones if z != option.availability_zone), key=lambda z: (price(z) is None, price(z) or 0, z)
    )
    return [(z, price(z)) for z in [option.availability_zone, *others]]


def safe_on_demand_prices(session, instance_types: list[str], region: str) -> tuple[dict[str, float], str | None]:
    """Like on_demand_prices, but returns a warning instead of failing (e.g. no pricing:GetProducts access)."""
    try:
        return on_demand_prices(session, instance_types, region), None
    except ClientError as e:
        return {}, f"Couldn't get on-demand prices ({e.response['Error']['Code']}); showing spot prices only."
